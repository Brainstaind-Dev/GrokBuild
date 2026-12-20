"""
HardwareSensorReader — Pad-Read (B).

Tick-Door A already seats HardwareSensor on the tick. B attaches here:
a reader that can take a fake bus in tests, or a live ADS1115 when AIN0 ACKs.
Silence is not connected. Missing chip / missing bus fail_open at the Sensor.
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Optional, Protocol

from .base import AbstractFeatureExtractor
from .schema import AbstractionOutput, DetailLevel


# ADS1115 single-ended full scale (PGA ±4.096 V → 15-bit magnitude).
ADC_FULL_SCALE_DEFAULT = 32767.0


def _adc_unit_or_none(adc: float | int, full_scale: float = ADC_FULL_SCALE_DEFAULT) -> float | None:
    """Unit in [0, 1], or None when the sample is garbage (not a number, NaN, +/-inf, bad full scale)."""
    try:
        v = float(adc)
    except (TypeError, ValueError):
        return None
    fs = float(full_scale) if full_scale else ADC_FULL_SCALE_DEFAULT
    if fs <= 0:
        return None
    u = v / fs
    if not math.isfinite(u):  # NaN or +/-inf (R154): a non-number is not a reading
        return None
    return max(0.0, min(1.0, u))


def _is_infinite(x: Any) -> bool:
    try:
        return math.isinf(float(x))
    except (TypeError, ValueError, OverflowError):
        return False


def _legacy_clamped_unit(raw: Any, unit: float | None, full_scale: float) -> float | None:
    """The unit the felt path read before R154: same as unit, except +/-inf keeps its old clamp (+inf 1.0, -inf 0.0)."""
    if unit is None and _is_infinite(raw):
        fs = float(full_scale) if full_scale else ADC_FULL_SCALE_DEFAULT
        if fs > 0:
            return 1.0 if float(raw) > 0 else 0.0
    return unit


def adc_to_unit(adc: float | int, full_scale: float = ADC_FULL_SCALE_DEFAULT) -> float:
    """Map a raw ADC count to FSR unit in [0, 1]. AIN0 only at B."""
    u = _adc_unit_or_none(adc, full_scale)
    return 0.0 if u is None else u


class AIN0Bus(Protocol):
    """Narrow bus: one analog channel. Fake in tests; ADS1115 later."""

    def read_ain0(self) -> int: ...


class FakeAIN0Bus:
    """In-process bus. No smbus2. Tests set `ain0` to a known (signed) count."""

    def __init__(self, ain0: int = 0, config_word: Optional[int] = None) -> None:
        self.ain0 = int(ain0)
        self.config_word = config_word  # None unless the fixture declares one

    def read_ain0(self) -> int:
        return int(self.ain0)


# ADS1115 default address; config = AIN0 vs GND, PGA ±4.096 V, single-shot, 128 SPS.
ADS1115_ADDR = 0x48
ADS1115_REG_CONV = 0x00
ADS1115_REG_CONFIG = 0x01
ADS1115_CONFIG_AIN0 = 0xC383


class ADS1115AIN0Bus:
    """Live AIN0. Only constructed after a successful probe in connect()."""

    config_word = ADS1115_CONFIG_AIN0  # the word read_ain0() writes before every conversion

    def __init__(self, smbus: Any, address: int = ADS1115_ADDR) -> None:
        self._smbus = smbus
        self._address = int(address)

    def read_ain0(self) -> int:
        cfg = ADS1115_CONFIG_AIN0
        self._smbus.write_i2c_block_data(
            self._address, ADS1115_REG_CONFIG, [(cfg >> 8) & 0xFF, cfg & 0xFF]
        )
        time.sleep(0.01)
        data = self._smbus.read_i2c_block_data(self._address, ADS1115_REG_CONV, 2)
        raw = (int(data[0]) << 8) | int(data[1])
        if raw > 32767:
            raw -= 65536
        return raw


class HardwareSensorReader(AbstractFeatureExtractor):
    """
    Physical reader with the same `read_all()` shape as VirtualSensorSimulator.

    `connect(bus=...)` is connected only after a successful AIN0 read.
    Never set connected on silence.
    """

    name = "hardware_tier1"

    def __init__(self, config: Dict[str, Any] | None = None):
        super().__init__(config)
        c = self.config or {}
        self._fail_open = bool(c.get("fail_open", True))
        self._full_scale = float(c.get("adc_full_scale", ADC_FULL_SCALE_DEFAULT))
        self._bus: Optional[AIN0Bus] = None
        self._connected = False
        self._injected = False  # bus handed in by connect(bus=...) (fake / fixture) vs opened live

    @property
    def connected(self) -> bool:
        return bool(self._connected)

    def connect(self, bus: Optional[AIN0Bus] = None) -> bool:
        """
        Attach a bus. FakeAIN0Bus in tests; live chip only if a read succeeds.
        Returns True only when AIN0 can be read. Silence stays disconnected.
        """
        self._connected = False
        self._injected = bus is not None
        candidate: Optional[AIN0Bus] = bus
        if candidate is None:
            candidate = self._try_live_bus()
        if candidate is None:
            return False
        try:
            candidate.read_ain0()
        except Exception:
            self._bus = None
            self._connected = False
            return False
        self._bus = candidate
        self._connected = True
        return True

    def _reconnect(self) -> bool:
        """
        One attempt, no wait, no scan. An injected bus is re-read as is. A live bus is closed and
        reopened on the declared i2c_bus / i2c_address only (the same path connect() uses).
        """
        if self._injected:
            if self._bus is None:
                return False
            try:
                self._bus.read_ain0()
            except Exception:
                return False
            return True
        old = getattr(self._bus, "_smbus", None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._bus = self._try_live_bus()
        return self._bus is not None

    def _try_live_bus(self) -> Optional[AIN0Bus]:
        """Optional ADS1115. No ACK / no smbus2 → None (fail_open at the Sensor)."""
        try:
            from smbus2 import SMBus  # type: ignore
        except Exception:
            return None
        bus_id = int((self.config or {}).get("i2c_bus", 1))
        addr = int((self.config or {}).get("i2c_address", ADS1115_ADDR))
        smbus = None
        try:
            smbus = SMBus(bus_id)
            live = ADS1115AIN0Bus(smbus, address=addr)
            live.read_ain0()
            return live
        except Exception:
            if smbus is not None:
                try:
                    smbus.close()
                except Exception:
                    pass
            return None

    def read_all(self) -> Dict[str, Any]:
        if not self._connected or self._bus is None:
            raise RuntimeError("HardwareSensorReader not connected. Call connect() first.")
        try:
            raw = self._bus.read_ain0()
        except Exception:
            # This poll is a READ_ERROR either way. Latch disconnected only if one reconnect fails.
            self._connected = self._reconnect()
            raise
        unit = _adc_unit_or_none(raw, self._full_scale)
        # Felt path unchanged (H-c): the legacy clamped fsr keeps what it read before, so +/-inf still
        # clamps there (1.0 / 0.0). Only the record is told the sample is a non-number.
        legacy = _legacy_clamped_unit(raw, unit, self._full_scale)
        now = time.perf_counter()
        packet: Dict[str, Any] = {
            "fsr": [0.0 if legacy is None else legacy, 0.0, 0.0, 0.0],  # AIN0 only
            "mpu": {"accel": [0.0, 0.0, 1.0], "gyro": [0.0, 0.0, 0.0]},
            "microphone": {"energy": 0.0, "onset": False},
            "dht22": {"ambient_temp": 0.0, "body_temp": 0.0},
            "ts": now,
        }
        if unit is None:
            # The packet keeps its legacy 0.0 (felt path unchanged); the record is told it is garbage.
            packet["fsr_invalid"] = True
        else:
            # R149, additive: the count as the chip gave it (signed, unclamped) and its config word.
            # The legacy clamped fsr unit above is what the felt path reads; these keys are for the record.
            packet["raw_counts"] = raw if isinstance(raw, int) and not isinstance(raw, bool) else None
            packet["config_word"] = getattr(self._bus, "config_word", None)
        return packet

    def process(
        self,
        raw_data: Dict[str, Any] | None = None,
        detail_level: DetailLevel = DetailLevel.NORMAL,
    ) -> AbstractionOutput:
        if raw_data is None:
            if not self._connected:
                raw_data = {
                    "fsr": [0.0, 0.0, 0.0, 0.0],
                    "ts": time.perf_counter(),
                }
            else:
                raw_data = self.read_all()
        return AbstractionOutput(
            events=[],
            features=[],
            state_summary=None,
            ts=float(raw_data.get("ts", 0.0) or 0.0),
        )
