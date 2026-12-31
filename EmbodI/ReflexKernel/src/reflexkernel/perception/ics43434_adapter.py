"""ICS-43434 I2S PCM capture adapter -> shared auditory bank core (provenance="hardware").

Honest provenance split ("fake is not flesh"):
  - VirtualAuditoryBank stays strictly provenance="virtual" and off AfferentBus.
  - This adapter stamps real mic streams provenance="hardware",
    source_path="hw:ics43434_<channel>" and feeds the SAME DSP core
    (auditory_bank_core). It stays off AfferentBus until live mic verification.

Framing (pure numpy, no new third-party dependency):
  - Stereo S32_LE frames: each ICS-43434 puts a 24-bit signed sample
    left-justified in its 32-bit I2S slot, so sample = raw >> 8 and
    full scale = sample / 2**23 (0 dBFS = 1.0). Never normalized per clip.
  - One ear per adapter: channel "left" = slot 0, "right" = slot 1.
  - 48 kHz -> 16 kHz by decimation by 3 through a symmetric windowed-sinc
    low-pass FIR (DC gain exactly 1); 16 kHz passes through unchanged.
  - Exact 800-sample (50 ms at 16 kHz) hops feed the shared DSP core.

Connection / fault semantics (as HardwareSensorReader):
  - connect() is True only after a successful, non-faulted read.
  - Bus read error or overrun: one _reconnect() (no device scan); if the retry
    still fails -> READ_ERROR.
  - Wrong shape, short read, non-finite, or a stuck all-zero raw block on the
    selected channel (exact bit-level dead-bus check, not an amplitude
    threshold) -> INVALID_READING.
  - Not connected -> NOT_CONNECTED.
  - A faulted hop is NEVER passed (as zeros or anything else) to the DSP core,
    so the bank's tick, hold and linger never advance on a fault.
No threshold numbers are introduced here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

import numpy as np

from ..types import ResidualReason
from . import auditory_bank_core as core
from .auditory_hop_tee import HopTee

PROVENANCE_HARDWARE: str = core.PROVENANCE_HARDWARE
SOURCE_PATH_PREFIX: str = "hw:ics43434_"
CHANNELS: Dict[str, int] = {"left": 0, "right": 1}
N_SLOTS: int = 2
BITS_IN_SLOT: int = 32
SAMPLE_BITS: int = 24
FULL_SCALE_24: float = float(2 ** (SAMPLE_BITS - 1))  # 2**23
BANK_RATE: int = core.SAMPLE_RATE  # 16000
SUPPORTED_BUS_RATES: Tuple[int, ...] = (16000, 48000)

# Anti-alias FIR for 48 kHz -> 16 kHz: cutoff at the 16 kHz Nyquist (8 kHz),
# i.e. 1/6 of 48 kHz. Odd length keeps the filter symmetric (linear phase).
DECIM_TAPS: int = 95
DECIM_CUTOFF: float = 1.0 / 6.0


class ICS43434ConnectError(RuntimeError):
    """The I2S backend library or device is unavailable."""


@runtime_checkable
class I2SPCMBus(Protocol):
    """Narrow I2S capture seam. read_frames returns (raw int32 (n, 2) frames, overrun)."""

    def open(self) -> None: ...

    def close(self) -> None: ...

    def read_frames(self, num_frames: int) -> Tuple[np.ndarray, bool]: ...


@dataclass(frozen=True)
class AuditoryCaptureStep:
    """One 50 ms hop as the adapter can honestly report it."""

    ok: bool
    pattern: Optional[Dict[str, Any]]
    reason: Optional[ResidualReason]
    error: Optional[str]
    provenance: str
    source_path: str
    marker: Optional[str] = None

    def __post_init__(self) -> None:
        if self.marker is not None:
            if (
                self.ok or self.pattern is not None
                or self.reason is not None or self.error is not None
            ):
                raise ValueError("a marker step carries no pattern, reason or error")
            return
        if self.ok and (self.pattern is None or self.reason is not None):
            raise ValueError("an ok step carries a pattern and no reason")
        if not self.ok and (self.pattern is not None or self.reason is None):
            raise ValueError("a faulted step carries a reason and no pattern")


# ------------------------------------------------------------------ framing


def unpack_s32_24in32(raw: np.ndarray) -> np.ndarray:
    """Left-justified 24-in-32 -> float64 full scale [-1.0, 1.0). No normalization."""
    r = np.asarray(raw)
    if not np.issubdtype(r.dtype, np.integer):
        raise ValueError(f"raw I2S frames must be integer S32_LE, got dtype {r.dtype}")
    s24 = np.right_shift(r.astype(np.int64), BITS_IN_SLOT - SAMPLE_BITS)
    return s24.astype(np.float64) / FULL_SCALE_24


def pack_s32_24in32(x: np.ndarray) -> np.ndarray:
    """Inverse helper for fixtures: float full scale -> left-justified 24-in-32 int32."""
    v = np.clip(
        np.round(np.asarray(x, dtype=np.float64) * FULL_SCALE_24),
        -FULL_SCALE_24,
        FULL_SCALE_24 - 1,
    )
    return np.left_shift(v.astype(np.int32), BITS_IN_SLOT - SAMPLE_BITS)


def design_decimator(num_taps: int = DECIM_TAPS, cutoff: float = DECIM_CUTOFF) -> np.ndarray:
    """Symmetric Hamming-windowed sinc low-pass, normalized to unity DC gain."""
    if num_taps < 3 or num_taps % 2 == 0:
        raise ValueError(f"num_taps must be odd and >= 3, got {num_taps}")
    m = np.arange(num_taps) - (num_taps - 1) / 2.0
    h = 2.0 * cutoff * np.sinc(2.0 * cutoff * m) * np.hamming(num_taps)
    return h / h.sum()


class _StreamingDecimator3:
    """Causal streaming FIR + keep-every-3rd, continuous across hops."""

    def __init__(self, taps: np.ndarray, factor: int) -> None:
        self.taps = np.asarray(taps, dtype=np.float64)
        self.factor = int(factor)
        self.reset()

    def reset(self) -> None:
        self._hist = np.zeros(len(self.taps) - 1)
        self._phase = 0  # index (mod factor) of the next input sample in the stream
        self._drop = 0  # outputs still inside the filter's start-up transient

    def process(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate([self._hist, x])
        y = np.convolve(buf, self.taps, mode="valid")  # len == len(x)
        if len(self.taps) > 1:
            self._hist = buf[len(buf) - (len(self.taps) - 1):]
        idx = np.arange(len(x))
        keep = ((idx + self._phase) % self.factor) == 0
        self._phase = (self._phase + len(x)) % self.factor
        out = y[keep]
        if self._drop:
            # Outputs whose FIR window is not yet full are not real samples; skip them
            # so the bank never hears a fabricated fade-in.
            skip = min(self._drop, len(out))
            out = out[skip:]
            self._drop -= skip
        return out


# ------------------------------------------------------------------ buses


class FakeI2SPCMBus:
    """Deterministic offline I2S bus for tests. Script faults per read.

    script entries (consumed one per read_frames call):
      None                      -> normal read from the queued stream
      "overrun"                 -> return data with overrun=True
      "short"                   -> return fewer frames than asked
      "shape"                   -> return a mono (n,) array
      Exception instance/class  -> raise it
    Frames are stereo int32 (n, 2). When the queued stream runs out, reads
    return zeros (an exhausted queue looks like a stuck bus).
    """

    def __init__(
        self,
        frames: Optional[np.ndarray] = None,
        *,
        script: Optional[Sequence[Any]] = None,
        fail_open: bool = False,
        reopen_failures: int = 0,
    ) -> None:
        self._frames = (
            np.zeros((0, N_SLOTS), dtype=np.int32)
            if frames is None
            else np.asarray(frames, dtype=np.int32)
        )
        self._pos = 0
        self._script: List[Any] = list(script or [])
        self._fail_open = bool(fail_open)
        self._reopen_failures = int(reopen_failures)
        self.is_open = False
        self.open_calls = 0
        self.close_calls = 0
        self.read_calls = 0
        self.read_sizes: List[int] = []

    def queue(self, frames: np.ndarray) -> None:
        rest = self._frames[self._pos:]
        self._frames = np.concatenate([rest, np.asarray(frames, dtype=np.int32)])
        self._pos = 0

    def push_script(self, *entries: Any) -> None:
        self._script.extend(entries)

    def open(self) -> None:
        self.open_calls += 1
        if self._fail_open:
            raise ICS43434ConnectError("fake I2S device unavailable")
        if self.open_calls > 1 and self._reopen_failures > 0:
            self._reopen_failures -= 1
            raise ICS43434ConnectError("fake I2S device disconnected")
        self.is_open = True

    def close(self) -> None:
        self.close_calls += 1
        self.is_open = False

    def read_frames(self, num_frames: int) -> Tuple[np.ndarray, bool]:
        self.read_calls += 1
        self.read_sizes.append(int(num_frames))
        if not self.is_open:
            raise ICS43434ConnectError("fake I2S bus is closed")
        action = self._script.pop(0) if self._script else None
        if isinstance(action, BaseException) or (
            isinstance(action, type) and issubclass(action, BaseException)
        ):
            raise action
        n = int(num_frames)
        take = self._frames[self._pos:self._pos + n]
        self._pos += len(take)
        if len(take) < n:
            take = np.concatenate([take, np.zeros((n - len(take), N_SLOTS), dtype=np.int32)])
        if action == "short":
            return take[: max(0, n - 1)].copy(), False
        if action == "shape":
            return take[:, 0].copy(), False
        return take.copy(), action == "overrun"


class SounddeviceI2SPCMBus:
    """Optional live backend. The sounddevice library is imported only inside open()."""

    def __init__(self, *, sample_rate: int = 48000, device: Any = None) -> None:
        self.sample_rate = int(sample_rate)
        self.device = device
        self._stream: Any = None

    def open(self) -> None:
        try:
            import sounddevice as sd
        except Exception as e:  # library missing
            raise ICS43434ConnectError(f"sounddevice unavailable: {e}") from e
        try:
            stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=N_SLOTS,
                dtype="int32",
                device=self.device,
            )
            stream.start()
        except Exception as e:
            raise ICS43434ConnectError(f"I2S input device unavailable: {e}") from e
        self._stream = stream

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def read_frames(self, num_frames: int) -> Tuple[np.ndarray, bool]:
        if self._stream is None:
            raise ICS43434ConnectError("I2S stream is not open")
        data, overflow = self._stream.read(int(num_frames))
        return np.asarray(data, dtype=np.int32), bool(overflow)


# ------------------------------------------------------------------ adapter


class ICS43434CaptureAdapter:
    """One ICS-43434 ear -> 50 ms hops -> shared auditory bank (provenance="hardware")."""

    def __init__(
        self,
        bus: Optional[I2SPCMBus] = None,
        *,
        channel: str = "left",
        bus_sample_rate: int = 48000,
        tau_linger: float = core.TAU_LINGER_DEFAULT,
        hop_tee: Optional[HopTee] = None,
    ) -> None:
        if channel not in CHANNELS:
            raise ValueError(f"channel must be one of {sorted(CHANNELS)}, got {channel!r}")
        if isinstance(bus_sample_rate, bool) or bus_sample_rate not in SUPPORTED_BUS_RATES:
            raise ValueError(
                f"bus_sample_rate must be one of {SUPPORTED_BUS_RATES}, got {bus_sample_rate!r}"
            )
        self.channel = channel
        self.slot = CHANNELS[channel]
        self.bus_sample_rate = int(bus_sample_rate)
        self.factor = self.bus_sample_rate // BANK_RATE
        self.source_path = f"{SOURCE_PATH_PREFIX}{channel}"
        self.provenance = PROVENANCE_HARDWARE
        self._bus: Optional[I2SPCMBus] = bus
        self._connected = False
        self.bank: Dict[str, Any] = core.build_bank(
            provenance=PROVENANCE_HARDWARE, source_path=self.source_path, tau_linger=tau_linger
        )
        self._decim = (
            _StreamingDecimator3(design_decimator(), self.factor) if self.factor > 1 else None
        )
        self._pending16: List[np.ndarray] = []
        self._pending_n = 0
        self.reconnect_attempts = 0
        # H-o: single-capture tee. This adapter is the only I2S owner; Stream B
        # subscribes here and never opens the bus.
        if hop_tee is not None and (
            hop_tee.provenance, hop_tee.source_path
        ) != (self.provenance, self.source_path):
            raise ValueError("hop_tee provenance/source_path must match this adapter")
        self.hop_tee: HopTee = hop_tee or HopTee(
            provenance=self.provenance, source_path=self.source_path
        )

    @property
    def connected(self) -> bool:
        return bool(self._connected)

    @property
    def bank_tick(self) -> int:
        return int(self.bank["_state"]["tick"])

    def _hop_frames(self) -> int:
        return core.HOP * self.factor

    # ---------------------------------------------------------- connection

    def _open_live_bus(self) -> Optional[I2SPCMBus]:
        bus = SounddeviceI2SPCMBus(sample_rate=self.bus_sample_rate)
        try:
            bus.open()
        except Exception:
            return None
        return bus

    def connect(self, bus: Optional[I2SPCMBus] = None) -> bool:
        """True only after a successful, non-faulted read. Never connected on open alone."""
        self._connected = False
        if bus is not None:
            self._bus = bus
        candidate = self._bus
        if candidate is None:
            candidate = self._open_live_bus()
            if candidate is None:
                return False
            self._bus = candidate
        else:
            try:
                candidate.open()
            except Exception:
                return False
        raw, why, _ = self._read_block(candidate)
        if why is not None or raw is None:
            self._safe_close(candidate)
            return False
        self._connected = True
        # The probe block only proves the link answers; capture starts fresh at step().
        self._reset_stream()
        return True

    def _reconnect(self) -> bool:
        """One attempt, no scan. Close and reopen the same bus/device only."""
        self.reconnect_attempts += 1
        bus = self._bus
        if bus is None:
            return False
        self._safe_close(bus)
        try:
            bus.open()
        except Exception:
            return False
        return True

    @staticmethod
    def _safe_close(bus: Any) -> None:
        try:
            bus.close()
        except Exception:
            pass

    def close(self) -> None:
        if self._bus is not None:
            self._safe_close(self._bus)
        self._connected = False

    def _reset_stream(self) -> None:
        if self._decim is not None:
            self._decim.reset()
            # Full FIR windows only: the first (taps-1) filtered samples are start-up.
            self._decim._drop = -(-(len(self._decim.taps) - 1) // self.factor)
        self._pending16 = []
        self._pending_n = 0

    # ---------------------------------------------------------- reading

    def _read_block(
        self, bus: I2SPCMBus
    ) -> Tuple[Optional[np.ndarray], Optional[ResidualReason], Optional[str]]:
        """(selected-channel raw int32 block, fault reason, message)."""
        try:
            frames, overrun = bus.read_frames(self._hop_frames())
        except Exception as e:
            return None, ResidualReason.READ_ERROR, f"I2S read failed: {e}"
        if overrun:
            return None, ResidualReason.READ_ERROR, "I2S overrun"
        return self._validate(frames)

    def _validate(
        self, frames: Any
    ) -> Tuple[Optional[np.ndarray], Optional[ResidualReason], Optional[str]]:
        try:
            arr = np.asarray(frames)
        except Exception:
            return None, ResidualReason.INVALID_READING, "I2S frames are not an array"
        if arr.ndim != 2 or arr.shape[1] != N_SLOTS:
            return None, ResidualReason.INVALID_READING, (
                f"expected stereo (n, 2) frames, got {arr.shape}"
            )
        if arr.shape[0] != self._hop_frames():
            return None, ResidualReason.INVALID_READING, (
                f"short/long read: {arr.shape[0]} frames, expected {self._hop_frames()}"
            )
        if not np.issubdtype(arr.dtype, np.integer):
            try:
                finite = bool(np.all(np.isfinite(arr.astype(np.float64))))
            except Exception:
                finite = False
            if not finite:
                return None, ResidualReason.INVALID_READING, "non-finite I2S samples"
            return None, ResidualReason.INVALID_READING, (
                f"expected integer S32_LE, got {arr.dtype}"
            )
        ch = arr[:, self.slot]
        if np.all(ch == 0):
            return None, ResidualReason.INVALID_READING, "stuck all-zero I2S block (dead bus)"
        return ch.astype(np.int64), None, None

    def _absorb(self, raw_channel: np.ndarray) -> None:
        x = unpack_s32_24in32(raw_channel)
        if self._decim is not None:
            x = self._decim.process(x)
        self._pending16.append(x)
        self._pending_n += len(x)

    def _fault(self, reason: ResidualReason, error: str) -> AuditoryCaptureStep:
        # H-o: faulted steps reach Stream B as explicit gap markers (never the bank).
        self.hop_tee.publish_gap(reason, error)
        return AuditoryCaptureStep(
            ok=False, pattern=None, reason=reason, error=error,
            provenance=self.provenance, source_path=self.source_path,
        )

    def step(self) -> AuditoryCaptureStep:
        """Capture one 50 ms hop and hear it. Faulted hops never reach the bank."""
        if not self._connected or self._bus is None:
            return self._fault(ResidualReason.NOT_CONNECTED, "ICS-43434 adapter not connected")

        # Gather until one full 800-sample hop is buffered (normally one read).
        while self._pending_n < core.HOP:
            raw, why, msg = self._read_block(self._bus)
            if why is ResidualReason.READ_ERROR:
                if not self._reconnect():
                    self._connected = False
                    return self._fault(why, f"{msg}; reconnect failed")
                raw, why, msg = self._read_block(self._bus)
                if why is ResidualReason.READ_ERROR:
                    self._connected = False
                    return self._fault(why, f"{msg}; retry after reconnect failed")
            if why is not None or raw is None:
                return self._fault(
                    why or ResidualReason.INVALID_READING, msg or "invalid I2S block"
                )
            self._absorb(raw)

        buf = np.concatenate(self._pending16)
        hop, rest = buf[: core.HOP], buf[core.HOP:]
        self._pending16 = [rest] if len(rest) else []
        self._pending_n = len(rest)
        if not np.all(np.isfinite(hop)):
            return self._fault(ResidualReason.INVALID_READING, "non-finite samples after framing")
        pattern = core.tick_bank(self.bank, hop, provenance=PROVENANCE_HARDWARE)
        # H-o: fork right after the hop is validated and Stream A has heard it.
        # publish_hop never blocks, never raises, and never alters Stream A.
        self.hop_tee.publish_hop(hop, pattern)
        return AuditoryCaptureStep(
            ok=True, pattern=pattern, reason=None, error=None,
            provenance=self.provenance, source_path=self.source_path,
        )


# ------------------------------------------------------------------ stereo 48 kHz (Pi 5)
#
# Pi 5 contract (Volta + Tender, 2026-12-28): dtparam=i2s=on +
# dtoverlay=googlevoicehat-soundcard -> ALSA card sndrpigooglevoi (plughw:<N>,0),
# fixed 48 kHz, 2 channels, S32_LE (64 BCLK per frame).
#   Ch 0 = Left ear  (SEL strapped to GND)
#   Ch 1 = Right ear (SEL strapped to 3.3 V)
# Verified by the L/R tap test (+12..20 dB separation on every tap).
# The single-ear ICS43434CaptureAdapter above is unchanged.

STEREO_BUS_RATE: int = 48000
STEREO_DECIM: int = STEREO_BUS_RATE // BANK_RATE  # 3
STEREO_HOP_FRAMES: int = core.HOP * STEREO_DECIM  # 2400 frames = 50 ms at 48 kHz
# H-aj: microphone settling after every stream open is never felt sound.
# Evidence: 4 hops over threshold at open; Tender skipped 5 by hand.
WAKING_HUSH_HOPS: int = 4  # 0.20 s at 50 ms hops
EAR_OPENED: str = "the ear opened"
FULL_SCALE_32: float = float(2 ** (BITS_IN_SLOT - 1))  # 2**31
DC_BLOCK_HZ: float = 30.0  # ~20-40 Hz causal DC-blocking high-pass
STEREO_DECIM_TAPS: int = 127
STEREO_DECIM_CUTOFF_HZ: float = 7000.0  # -6 dB near 7 kHz; >= 8 kHz (16 kHz Nyquist) in stopband
ALSA_CARD_NAME: str = "sndrpigooglevoi"
SOURCE_PATH_STEREO: str = f"{SOURCE_PATH_PREFIX}stereo"
EAR_SOURCE_PATHS: Dict[str, str] = {
    "left": f"{SOURCE_PATH_PREFIX}left",
    "right": f"{SOURCE_PATH_PREFIX}right",
}


def decode_s32le_stereo(raw: np.ndarray) -> np.ndarray:
    """Interleaved stereo S32_LE (n, 2) int32 -> float64 (n, 2), sample / 2**31.

    Column 0 = Left ear (Ch 0, SEL=GND), column 1 = Right ear (Ch 1, SEL=3.3V).
    Fixed reference (0 dBFS = 1.0); never normalized per clip. On 24-bit
    left-justified words (low 8 slot bits zero) this equals
    unpack_s32_24in32, i.e. (sample >> 8) / 2**23.
    """
    r = np.asarray(raw)
    if not np.issubdtype(r.dtype, np.integer):
        raise ValueError(f"raw I2S frames must be integer S32_LE, got dtype {r.dtype}")
    if r.ndim != 2 or r.shape[1] != N_SLOTS:
        raise ValueError(f"expected stereo (n, 2) frames, got shape {r.shape}")
    return r.astype(np.float64) / FULL_SCALE_32


class StreamingDCBlock:
    """Causal first-order DC-blocking high-pass, state kept across hops.

    y[n] = x[n] - x[n-1] + R * y[n-1],  R = exp(-2*pi*fc/fs).
    Streaming a signal in blocks gives bit-identical output to one whole call,
    so hop seams carry no clicks.
    """

    def __init__(self, sample_rate: int = STEREO_BUS_RATE, cutoff_hz: float = DC_BLOCK_HZ) -> None:
        if not (0.0 < float(cutoff_hz) < float(sample_rate) / 2.0):
            raise ValueError(f"cutoff_hz must be in (0, fs/2), got {cutoff_hz!r}")
        self.sample_rate = int(sample_rate)
        self.cutoff_hz = float(cutoff_hz)
        self.r = float(np.exp(-2.0 * np.pi * self.cutoff_hz / self.sample_rate))
        self.reset()

    def reset(self) -> None:
        self._x1 = 0.0
        self._y1 = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        y = np.empty(len(x), dtype=np.float64)
        x1, y1, r = self._x1, self._y1, self.r
        for i in range(len(x)):
            xi = float(x[i])
            y1 = xi - x1 + r * y1
            x1 = xi
            y[i] = y1
        self._x1, self._y1 = x1, y1
        return y


def design_stereo_decimator(
    num_taps: int = STEREO_DECIM_TAPS, cutoff_hz: float = STEREO_DECIM_CUTOFF_HZ
) -> np.ndarray:
    """Anti-alias low-pass for 48 kHz -> 16 kHz (unity DC gain, linear phase)."""
    return design_decimator(num_taps, float(cutoff_hz) / STEREO_BUS_RATE)


@dataclass(frozen=True)
class StereoHop:
    """One 50 ms hop after DC-block + 3:1 decimation, at 16 kHz, float64."""

    left: np.ndarray  # 800 samples, Ch 0, hw:ics43434_left
    right: np.ndarray  # 800 samples, Ch 1, hw:ics43434_right
    mono: np.ndarray  # 800 samples fed to the bank / HopTee
    left_live: bool  # False when the left slot was stuck all-zero in this hop's blocks
    right_live: bool
    sample_rate: int = BANK_RATE

    @property
    def ears_present(self) -> List[str]:
        out = []
        if self.left_live:
            out.append(EAR_SOURCE_PATHS["left"])
        if self.right_live:
            out.append(EAR_SOURCE_PATHS["right"])
        return out


class ICS43434Stereo48kAdapter(ICS43434CaptureAdapter):
    """Both ICS-43434 ears from one 48 kHz S32_LE stereo capture (sndrpigooglevoi).

    Per hop: decode both slots -> per-ear stateful ~30 Hz DC block ->
    per-ear stateful anti-aliased 3:1 decimation -> 800 left + 800 right +
    800 mono at 16 kHz. Mono = (L + R) / 2 when both ears are live; when one
    slot is stuck all-zero (that ear dropped) mono = the live ear alone, so a
    single-ear dropout never halves or silences the ear that is still hearing.
    Both slots stuck all-zero -> INVALID_READING, as the single-ear adapter.

    Connection, overrun and fault semantics are inherited. H-aj: the first
    WAKING_HUSH_HOPS hops after every open are discarded and never reach the bank.
    H-ak: a successful reconnect resets the stream and publishes a gap marker
    before applying the same hush. Faulted hops never reach the bank.
    """

    def __init__(
        self,
        bus: Optional[I2SPCMBus] = None,
        *,
        tau_linger: float = core.TAU_LINGER_DEFAULT,
        hop_tee: Optional[HopTee] = None,
        dc_block_hz: float = DC_BLOCK_HZ,
        device: Any = None,
        on_audio_hop: Optional[Callable[[int, np.ndarray], None]] = None,
    ) -> None:
        super().__init__(
            bus,
            channel="left",
            bus_sample_rate=STEREO_BUS_RATE,
            tau_linger=tau_linger,
            hop_tee=None,
        )
        self.source_path = SOURCE_PATH_STEREO
        self.bank = core.build_bank(
            provenance=PROVENANCE_HARDWARE, source_path=self.source_path, tau_linger=tau_linger
        )
        if hop_tee is not None and (
            hop_tee.provenance, hop_tee.source_path
        ) != (self.provenance, self.source_path):
            raise ValueError("hop_tee provenance/source_path must match this adapter")
        self.hop_tee = hop_tee or HopTee(
            provenance=self.provenance, source_path=self.source_path
        )
        self.device = device
        self._taps = design_stereo_decimator()
        self._dc = {
            "left": StreamingDCBlock(STEREO_BUS_RATE, dc_block_hz),
            "right": StreamingDCBlock(STEREO_BUS_RATE, dc_block_hz),
        }
        self._dec = {
            "left": _StreamingDecimator3(self._taps, STEREO_DECIM),
            "right": _StreamingDecimator3(self._taps, STEREO_DECIM),
        }
        self._on_audio_hop = on_audio_hop
        self._pending: Dict[str, List[np.ndarray]] = {"left": [], "right": [], "mono": []}
        self._pending_48k: List[np.ndarray] = []
        self._last_taken_48k: Optional[np.ndarray] = None
        self._live_flags: List[Tuple[int, bool, bool]] = []  # (mono samples, left_live, right_live)
        self.last_stereo_hop: Optional[StereoHop] = None
        self.last_stereo_48k: Optional[np.ndarray] = None
        self._hush_remaining = 0
        self._reset_stream()

    def _begin_hush(self) -> None:
        self._hush_remaining = WAKING_HUSH_HOPS
        self.hop_tee.publish_gap("EAR_OPENED", EAR_OPENED)

    def connect(self, bus: Optional[I2SPCMBus] = None) -> bool:
        if not super().connect(bus):
            return False
        self._begin_hush()
        return True

    def _reconnect(self) -> bool:
        if not super()._reconnect():
            return False
        self._reset_stream()
        self.hop_tee.publish_gap(ResidualReason.READ_ERROR, "I2S stream reconnected; audio gap")
        self._begin_hush()
        return True

    def _hop_frames(self) -> int:
        return STEREO_HOP_FRAMES

    def _open_live_bus(self) -> Optional[I2SPCMBus]:
        bus = SounddeviceI2SPCMBus(sample_rate=STEREO_BUS_RATE, device=self.device)
        try:
            bus.open()
        except Exception:
            return None
        return bus

    def _reset_stream(self) -> None:
        drop = -(-(len(self._taps) - 1) // STEREO_DECIM)
        for ear in ("left", "right"):
            self._dc[ear].reset()
            self._dec[ear].reset()
            self._dec[ear]._drop = drop
        self._pending = {"left": [], "right": [], "mono": []}
        self._pending_48k = []
        self._last_taken_48k = None
        self._pending16 = self._pending["mono"]
        self._pending_n = 0
        self._live_flags = []
        self.last_stereo_hop = None
        self.last_stereo_48k = None

    def _validate(
        self, frames: Any
    ) -> Tuple[Optional[np.ndarray], Optional[ResidualReason], Optional[str]]:
        """(stereo raw int32 (n, 2) block, fault reason, message)."""
        try:
            arr = np.asarray(frames)
        except Exception:
            return None, ResidualReason.INVALID_READING, "I2S frames are not an array"
        if arr.ndim != 2 or arr.shape[1] != N_SLOTS:
            return None, ResidualReason.INVALID_READING, (
                f"expected stereo (n, 2) frames, got {arr.shape}"
            )
        if arr.shape[0] != self._hop_frames():
            return None, ResidualReason.INVALID_READING, (
                f"short/long read: {arr.shape[0]} frames, expected {self._hop_frames()}"
            )
        if not np.issubdtype(arr.dtype, np.integer):
            return None, ResidualReason.INVALID_READING, (
                f"expected integer S32_LE, got {arr.dtype}"
            )
        if np.all(arr[:, 0] == 0) and np.all(arr[:, 1] == 0):
            return None, ResidualReason.INVALID_READING, "stuck all-zero I2S block (dead bus)"
        return arr.astype(np.int64), None, None

    def _absorb(self, raw_stereo: np.ndarray) -> None:
        left_live = not bool(np.all(raw_stereo[:, 0] == 0))
        right_live = not bool(np.all(raw_stereo[:, 1] == 0))
        x = decode_s32le_stereo(raw_stereo)
        out: Dict[str, np.ndarray] = {}
        dc48: Dict[str, np.ndarray] = {}
        for k, ear in enumerate(("left", "right")):
            y = self._dc[ear].process(x[:, k])
            dc48[ear] = y
            out[ear] = self._dec[ear].process(y)
        left, right = out["left"], out["right"]
        if left_live and right_live:
            mono = 0.5 * (left + right)
        elif left_live:
            mono = left.copy()
        else:
            mono = right.copy()
        n = min(len(left), len(right), len(mono))
        self._pending["left"].append(left[:n])
        self._pending["right"].append(right[:n])
        self._pending["mono"].append(mono[:n])
        if n > 0:
            n48 = n * STEREO_DECIM
            self._pending_48k.append(np.stack([dc48["left"], dc48["right"]], axis=1)[-n48:])
        self._live_flags.append((n, left_live, right_live))
        self._pending_n += n

    def _take_hop(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray, bool, bool]:
        hops: Dict[str, np.ndarray] = {}
        for key in ("left", "right", "mono"):
            buf = np.concatenate(self._pending[key]) if self._pending[key] else np.zeros(0)
            hops[key] = buf[: core.HOP]
            rest = buf[core.HOP:]
            self._pending[key] = [rest] if len(rest) else []
        if self._pending_48k:
            buf48 = np.concatenate(self._pending_48k, axis=0)
            n48 = core.HOP * STEREO_DECIM
            self._last_taken_48k = buf48[:n48]
            rest48 = buf48[n48:]
            self._pending_48k = [rest48] if len(rest48) else []
        else:
            self._last_taken_48k = None
        self._pending16 = self._pending["mono"]
        self._pending_n = len(self._pending["mono"][0]) if self._pending["mono"] else 0
        # Liveness over the blocks that produced this hop's samples.
        need = core.HOP
        left_live = right_live = False
        flags = self._live_flags
        while need > 0 and flags:
            n, ll, rl = flags[0]
            left_live = left_live or ll
            right_live = right_live or rl
            if n <= need:
                need -= n
                flags.pop(0)
            else:
                flags[0] = (n - need, ll, rl)
                need = 0
        return hops["left"], hops["right"], hops["mono"], left_live, right_live

    def _fault(self, reason: ResidualReason, error: str) -> AuditoryCaptureStep:
        self.last_stereo_hop = None
        self.last_stereo_48k = None
        return super()._fault(reason, error)

    def step(self) -> AuditoryCaptureStep:
        """Capture one 50 ms stereo hop; hear the mono mix. Faulted hops never reach the bank."""
        if not self._connected or self._bus is None:
            return self._fault(ResidualReason.NOT_CONNECTED, "ICS-43434 stereo adapter not connected")

        while self._pending_n < core.HOP:
            raw, why, msg = self._read_block(self._bus)
            if why is ResidualReason.READ_ERROR:
                if not self._reconnect():
                    self._connected = False
                    return self._fault(why, f"{msg}; reconnect failed")
                raw, why, msg = self._read_block(self._bus)
                if why is ResidualReason.READ_ERROR:
                    self._connected = False
                    return self._fault(why, f"{msg}; retry after reconnect failed")
            if why is not None or raw is None:
                return self._fault(
                    why or ResidualReason.INVALID_READING, msg or "invalid I2S block"
                )
            self._absorb(raw)

        left, right, mono, left_live, right_live = self._take_hop()
        if not (len(left) == len(right) == len(mono) == core.HOP):
            return self._fault(ResidualReason.INVALID_READING, "stereo hop length mismatch")
        if not all(np.all(np.isfinite(a)) for a in (left, right, mono)):
            return self._fault(ResidualReason.INVALID_READING, "non-finite samples after framing")
        if self._hush_remaining > 0:
            self._hush_remaining -= 1
            self.last_stereo_hop = None
            return AuditoryCaptureStep(
                ok=False, pattern=None, reason=None, error=None,
                provenance=self.provenance, source_path=self.source_path,
                marker=EAR_OPENED,
            )
        pattern = core.tick_bank(self.bank, mono, provenance=PROVENANCE_HARDWARE)
        self.hop_tee.publish_hop(mono, pattern)
        self.last_stereo_hop = StereoHop(
            left=left, right=right, mono=mono,
            left_live=left_live, right_live=right_live,
        )
        if self._last_taken_48k is not None and len(self._last_taken_48k) > 0:
            pcm16 = np.clip(np.round(self._last_taken_48k * 32767.0), -32768, 32767).astype("<i2")
            self.last_stereo_48k = pcm16
            if self._on_audio_hop is not None:
                self._on_audio_hop(self.hop_tee.next_hop_index - 1, pcm16)
        else:
            self.last_stereo_48k = None
        return AuditoryCaptureStep(
            ok=True, pattern=pattern, reason=None, error=None,
            provenance=self.provenance, source_path=self.source_path,
        )

def alsa_card_index(cards_text: str, card_id: str = ALSA_CARD_NAME) -> Optional[int]:
    """Index of the ALSA card whose ID is card_id, from /proc/asound/cards text.

    The ID is the short name in brackets, e.g. "sndrpigooglevoi". Returns None
    unless exactly one card has that ID.
    """
    found: List[int] = []
    for line in str(cards_text).splitlines():
        head, sep, rest = line.strip().partition("[")
        if not sep or not head.strip().isdigit():
            continue
        name, sep, _ = rest.partition("]")
        if sep and name.strip() == card_id:
            found.append(int(head))
    if len(found) != 1:
        return None
    return found[0]


def portaudio_input_for_card(devices: Sequence[Any], card_index: int) -> Optional[int]:
    """PortAudio input index for ALSA device 0 of card_index, or None unless unique.

    PortAudio ALSA names end in "(hw:<card>,<dev>)", or "(plughw:<card>,<dev>)"
    when PA_ALSA_PLUGHW is set. Matching that suffix uses the card index that
    the stable card ID resolved to, not a hardcoded index.
    """
    suffixes = (f"(hw:{int(card_index)},0)", f"(plughw:{int(card_index)},0)")
    matches: List[int] = []
    for dev in devices:
        if int(dev.get("max_input_channels", 0) or 0) < N_SLOTS:
            continue
        name = str(dev.get("name", ""))
        if name.endswith(suffixes):
            matches.append(int(dev["index"]))
    if len(matches) != 1:
        return None
    return matches[0]


def resolve_live_ear_device(
    *,
    cards_text: Optional[str] = None,
    devices: Optional[Sequence[Any]] = None,
    card_id: str = ALSA_CARD_NAME,
) -> Tuple[Optional[int], Optional[str]]:
    """(PortAudio input index, None) or (None, why the ears are absent).

    Never returns the PortAudio default device.
    """
    if cards_text is None:
        try:
            with open("/proc/asound/cards", "r", encoding="utf-8", errors="replace") as fh:
                cards_text = fh.read()
        except OSError as e:
            return None, f"cannot read /proc/asound/cards: {e}"
    card = alsa_card_index(cards_text, card_id)
    if card is None:
        return None, f"ALSA card {card_id} not found"
    if devices is None:
        try:
            import sounddevice as sd
        except Exception as e:
            return None, f"sounddevice unavailable: {e}"
        try:
            devices = list(sd.query_devices())
        except Exception as e:
            return None, f"PortAudio device query failed: {e}"
    index = portaudio_input_for_card(devices, card)
    if index is None:
        return None, f"no unique PortAudio input for ALSA card {card_id} (card {card})"
    return index, None
