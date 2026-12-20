"""
HardwareSensor — Tick-Door seat.

A real Perception `Sensor` so one poll hits kernel.step.
Physical reader is optional; missing chip / missing bus → empty poll (fail_open).
Tests inject raw packets via `force_raw` (no board).
C1-record: a failed read is recorded honestly (`last_records`), never as a physical 0.0
Stimulus. Only NOT_CONNECTED is missing (NOT_REACHED, counted in polls_missed); a read error
or garbage is FAULT. The feel-cache path is unchanged (C1-feel waits on Q4).
Pad-Read (B): bind_backend(HardwareSensorReader); same poll updates feel-cache.
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..types import Modality, Residual, ResidualReason, ResidualState, RestStatus, Stimulus
from .base import Sensor
from .ceiling_sitting import CeilingSitting
from .extract_tier1 import extract_tier1, fsr_to_unit, is_non_number
from .rest_sitting import RestSitting, RestTexture


class HardwareSensor(Sensor):
    name = "hardware"
    modality = Modality.TOUCH

    def __init__(self, config: Optional[dict | object] = None) -> None:
        super().__init__(config)
        c = (
            self.config
            if isinstance(self.config, dict)
            else (
                self.config.model_dump()
                if hasattr(self.config, "model_dump")
                else dict(self.config or {})
            )
        )
        self._fail_open = bool(c.get("fail_open", True))
        self._fsr_threshold = float(c.get("fsr_threshold", 0.0))
        self._afterglow_tau_s = float(c.get("afterglow_tau_s", 35.0))  # covers ~30s feel sample window
        self._afterglow = 0.0
        self._afterglow_ts: Optional[float] = None
        self._forced: Optional[Dict[str, Any]] = None
        self._forced_invalid = False  # force_raw got no usable channel-0 value (it pads 0.0 into _forced)
        self._glow_basis: Optional[ResidualState] = None
        self._last_records: Tuple[Residual, ...] = ()
        self._records_fresh = False
        self._polls_missed = 0  # consecutive NOT_CONNECTED polls on channel 0
        self._rest: Optional[RestSitting] = None  # R150: None until a sitting is witnessed; never zero
        self._ceiling: Optional[CeilingSitting] = None  # H-b: None until a full press is witnessed; never a number
        self._backend: Any = None
        self._map_owned = False
        self._feel_cache: Optional[Callable[[List[Any]], None]] = None
        force_fsr = c.get("force_fsr")
        if force_fsr is not None:
            self.force_raw({"fsr": [float(force_fsr), 0.0, 0.0, 0.0]})

    @property
    def last_records(self) -> Tuple[Residual, ...]:
        """Per-channel records from the latest poll (channel 0 = AIN0 seat; 1-3 CHANNEL_ABSENT)."""
        return self._last_records

    @property
    def rest_sitting(self) -> Optional[RestSitting]:
        return self._rest

    def set_rest_sitting(self, sitting: Optional[RestSitting]) -> None:
        """R150: install this seat's witnessed empty sitting (None forgets it). Record only, never felt."""
        if sitting is not None and not isinstance(sitting, RestSitting):
            raise TypeError("set_rest_sitting takes a RestSitting from describe_sitting()")
        self._rest = sitting

    @property
    def ceiling_sitting(self) -> Optional[CeilingSitting]:
        return self._ceiling

    def set_ceiling_sitting(self, sitting: Optional[CeilingSitting]) -> None:
        """H-b: install this seat's witnessed full press (None forgets it). Record only, never felt."""
        if sitting is not None and not isinstance(sitting, CeilingSitting):
            raise TypeError("set_ceiling_sitting takes a CeilingSitting from describe_full_press()")
        self._ceiling = sitting

    def take_records(self) -> Tuple[Residual, ...]:
        """Records from a poll not yet handed on; () when no poll ran since the last take."""
        if not self._records_fresh:
            return ()
        self._records_fresh = False
        return self._last_records

    def bind_backend(self, backend: Any) -> None:
        """Pad-Read: HardwareSensorReader (fake bus or live chip). Same read_all() shape as Virtual."""
        self._backend = backend

    def set_map_owned(self, owned: bool) -> None:
        """PR1: map owns this site. Gone must not resurrect force_raw as flesh."""
        self._map_owned = bool(owned)
        if self._map_owned:
            self._forced = None
            self._forced_invalid = False

    def bind_feel_cache(self, setter: Callable[[List[Any]], None]) -> None:
        """Same poll writes feel-cache. No second Sensor. No twin."""
        self._feel_cache = setter

    def force_raw(self, raw: Optional[Mapping[str, Any]]) -> None:
        """Bench inject in unit [0, 1]. None clears. Out-of-range FSR saturates; never leaks raw."""
        if raw is None:
            self._forced = None
            self._forced_invalid = False
            return
        d = dict(raw)
        fsr = d.get("fsr")
        self._forced_invalid = not (
            isinstance(fsr, (list, tuple)) and fsr and fsr_to_unit(fsr[0]) is not None
        ) or (isinstance(fsr, (list, tuple)) and bool(fsr) and is_non_number(fsr[0]))  # R154: +/-inf too
        if isinstance(fsr, (list, tuple)):
            units: List[float] = []
            for x in fsr:
                u = fsr_to_unit(x)
                units.append(0.0 if u is None else u)
            while len(units) < 4:
                units.append(0.0)
            d["fsr"] = units[:4]
        self._forced = d

    def _read_raw(self) -> Optional[Dict[str, Any]]:
        return self._read_classified()[0]

    def _read_classified(self) -> Tuple[Optional[Dict[str, Any]], Optional[ResidualReason]]:
        """(packet, why_not). why_not names the failure when channel 0 did not answer."""
        if not self._map_owned and self._forced is not None:
            return dict(self._forced), (ResidualReason.INVALID_READING if self._forced_invalid else None)
        return self._read_backend_classified()

    def _read_backend(self) -> Optional[Dict[str, Any]]:
        return self._read_backend_classified()[0]

    def _read_backend_classified(self) -> Tuple[Optional[Dict[str, Any]], Optional[ResidualReason]]:
        if self._backend is None:
            return None, ResidualReason.NOT_ENUMERATED
        if hasattr(self._backend, "connected") and not self._backend.connected:
            return None, ResidualReason.NOT_CONNECTED
        try:
            if hasattr(self._backend, "read_all"):
                return dict(self._backend.read_all() or {}), None
        except Exception:
            if not self._fail_open:
                raise
            return None, ResidualReason.READ_ERROR
        return None, ResidualReason.NOT_CONNECTED  # bound, but nothing to read with

    def _advance_afterglow(self, fast: float, now: float) -> float:
        """Instant attack, exponential release. Same [0, 1] unit as Stimulus.value."""
        tau = max(1e-6, self._afterglow_tau_s)
        prev_ts = self._afterglow_ts
        self._afterglow_ts = now
        if fast >= self._afterglow:
            self._afterglow = fast
        elif prev_ts is not None:
            dt = max(0.0, now - prev_ts)
            self._afterglow *= math.exp(-dt / tau)
        if self._afterglow < 1e-3:
            self._afterglow = 0.0
        return self._afterglow

    def poll(self) -> List[Stimulus]:
        try:
            raw, why = self._read_classified()
            now = time.perf_counter()
            fast = 0.0
            if raw:
                fsr = raw.get("fsr") or []
                if isinstance(fsr, (list, tuple)) and fsr:
                    u = fsr_to_unit(fsr[0])
                    fast = 0.0 if u is None else u
            glow = self._advance_afterglow(fast, now)
            if why is None:
                why = _channel0_fault(raw)
            self._last_records = self._build_records(now, why, fast, glow, raw)
            if not raw and glow <= self._fsr_threshold:
                if self._feel_cache is not None:
                    self._feel_cache([])
                return []
            packet: Dict[str, Any] = dict(raw) if raw else {"fsr": [fast, 0.0, 0.0, 0.0]}
            fsr = list(packet.get("fsr") or [fast, 0.0, 0.0, 0.0])
            while len(fsr) < 4:
                fsr.append(0.0)
            fsr[0] = fast
            packet["fsr"] = fsr
            packet["afterglow"] = glow
            # C1-record: the packet above is fabricated when channel 0 did not answer.
            # It still feeds the felt path (unchanged); it never becomes a physical Stimulus.
            stims = (
                extract_tier1(packet, source=self.name, fsr_threshold=self._fsr_threshold)
                if why is None
                else []
            )
            if self._feel_cache is not None:
                self._feel_cache(_feel_from_raw(packet, threshold=self._fsr_threshold))
            return stims
        except Exception:
            if not self._fail_open:
                raise
            self._last_records = self._build_records(
                time.perf_counter(), ResidualReason.STAGE_ERROR, 0.0, self._afterglow
            )
            return []

    def _build_records(
        self,
        now: float,
        why: Optional[ResidualReason],
        fast: float,
        glow: float,
        raw: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[Residual, ...]:
        """One record per channel. Channel 0 is the AIN0 seat; 1-3 are padding in the raw packet."""
        if why is None:
            state = ResidualState.PRESENT if fast > self._fsr_threshold else ResidualState.QUIET
            force: Optional[float] = fast
            if fast > 0.0 and glow == fast:
                self._glow_basis = state  # this answer (re)attacked the glow
        elif why is ResidualReason.NOT_ENUMERATED:
            state, force = ResidualState.NOT_THERE, None
        elif why is ResidualReason.NOT_CONNECTED:
            state, force = ResidualState.NOT_REACHED, None
        else:
            state, force = ResidualState.FAULT, None
        self._polls_missed = self._polls_missed + 1 if state is ResidualState.NOT_REACHED else 0
        if glow <= 0.0:
            self._glow_basis = None
        glow_out = glow if glow > 0.0 else None
        basis = None if glow_out is None else (state if why is not None else (self._glow_basis or state))
        counts = _whole(raw.get("raw_counts")) if (why is None and raw) else None
        word = _whole(raw.get("config_word")) if (why is None and raw) else None
        rest_status, departure = self._rest_view(counts, word, answered=why is None)
        clipped = self._clipped(counts, word, answered=why is None)
        ch0 = Residual(
            stage_id=self.name, channel=0, site="torso_front", state=state, reason=why,
            force=force, afterglow=glow_out, afterglow_basis=basis, t_read=now,
            polls_missed=self._polls_missed, raw_counts=counts, config_word=word,
            rest_status=rest_status, rest_departure=departure, clipped=clipped,
        )
        absent = tuple(
            Residual(
                stage_id=self.name, channel=i, site=None, state=ResidualState.NOT_THERE,
                reason=ResidualReason.CHANNEL_ABSENT, force=None, afterglow=None,
                afterglow_basis=None, t_read=now,
            )
            for i in (1, 2, 3)
        )
        self._records_fresh = True
        return (ch0,) + absent

    def _rest_view(
        self, counts: Optional[int], word: Optional[int], *, answered: bool
    ) -> Tuple[RestStatus, Optional[float]]:
        rest = self._rest
        if rest is None:
            return RestStatus.UNWITNESSED, None
        if rest.texture is RestTexture.MISSING_UNKNOWN:
            return RestStatus.TEXTURE_MISSING_UNKNOWN, None
        if answered and word != rest.config_word:
            return RestStatus.CONFIG_MISMATCH, None
        if counts is None:
            return RestStatus.WITNESSED, None
        return RestStatus.WITNESSED, counts - rest.mean


    def _clipped(self, counts: Optional[int], word: Optional[int], *, answered: bool) -> bool:
        """H-b: True only for an answered read with a count, under the ceiling sitting's config word,
        at or above the seat's witnessed ceiling. "At or above, more unknown"; never a measured maximum."""
        top = self._ceiling
        if top is None or not answered or counts is None or word != top.config_word:
            return False
        return counts >= top.ceiling


def _whole(x: Any) -> Optional[int]:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def _channel0_fault(raw: Optional[Mapping[str, Any]]) -> Optional[ResidualReason]:
    """INVALID_READING when a packet came back but channel 0 carries nothing usable."""
    if not raw:
        return ResidualReason.INVALID_READING  # an empty answer is not a zero
    if raw.get("fsr_invalid"):
        return ResidualReason.INVALID_READING
    fsr = raw.get("fsr")
    if not isinstance(fsr, (list, tuple)) or not fsr or fsr_to_unit(fsr[0]) is None:
        return ResidualReason.INVALID_READING
    if is_non_number(fsr[0]):
        return ResidualReason.INVALID_READING  # R154: +/-inf is not a reading
    return None


def _feel_from_raw(raw: Mapping[str, Any], *, threshold: float = 0.0) -> List[Any]:
    """Sternum / torso_front sensation from the same AIN0 poll. No second extract fork."""
    try:
        from ..abstraction.schema import Sensation, SensationCategory, TemporalQuality
    except Exception:
        return []
    fsr = raw.get("fsr") or []
    if not isinstance(fsr, (list, tuple)) or not fsr:
        return []
    fast = fsr_to_unit(fsr[0])
    if fast is None:
        fast = 0.0
    glow = fsr_to_unit(raw.get("afterglow"))
    if glow is None:
        glow = fast
    felt = max(fast, glow)
    if felt <= threshold:
        return []
    lingering = fast <= threshold < felt
    return [
        Sensation(
            description=(
                f"Afterglow at the sternum ({felt:.2f})."
                if lingering
                else f"Pressure at the sternum ({felt:.2f})."
            ),
            zone="torso_front",
            intensity=felt,
            category=SensationCategory.CONTACT_PRESSURE,
            temporal_quality=(
                TemporalQuality.LINGERING if lingering else TemporalQuality.SUSTAINED
            ),
            source_features=["fsr.0"],
            ts=float(raw.get("ts") or time.perf_counter()),
            confidence=felt,
        )
    ]


def physical_seat_active(kernel: Any) -> bool:
    """True when Tick-Door HardwareSensor is on the live registry."""
    perc = getattr(kernel, "perception", None)
    getter = getattr(perc, "get", None)
    if not callable(getter):
        return False
    try:
        return getter("hardware") is not None
    except Exception:
        return False


def merge_feel_cache(
    physical: List[Any],
    virtual: List[Any],
    max_count: int = 3,
    *,
    physical_seat: bool = False,
) -> List[Any]:
    """Physical Tick-Door / Pad-Read first; virtual fills remaining slots.

    When physical_seat is True and physical is empty (present@0 / gone /
    fail_open with no afterglow), do not costume emptiness with virtual warmth.
    Sim-only (no hardware seat) still uses virtual. No twin.
    """
    n = max(0, int(max_count))
    phys = list(physical or [])
    if physical_seat and not phys:
        return []
    merged: List[Any] = list(phys)
    for s in virtual or []:
        if len(merged) >= n:
            break
        merged.append(s)
    return merged[:n]
