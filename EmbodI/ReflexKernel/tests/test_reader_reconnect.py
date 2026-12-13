"""
HardwareSensorReader reconnect-before-latch (Bob 2026-12-13), sim only.

A raised read is a READ_ERROR for that poll (FAULT, not missing). The reader then makes one
reconnect attempt on the declared bus. Only if that fails does it latch disconnected, after which
polls are NOT_REACHED/NOT_CONNECTED and Coherence notices absence at 5. No I2C scan, ever.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, List

import pytest

from reflexkernel.abstraction.hardware import ADS1115_ADDR, HardwareSensorReader
from reflexkernel.coherence import Coherence
from reflexkernel.kernel import ReflexKernel
from reflexkernel.types import ResidualReason as R, ResidualState as S

RK = Path(__file__).resolve().parents[1]


class ScriptBus:
    """Each read_ain0() call takes the next outcome: an int count, or "raise". Last one repeats."""

    def __init__(self, script: List[Any]) -> None:
        self.script = list(script)
        self.calls = 0

    def read_ain0(self) -> int:
        i = min(self.calls, len(self.script) - 1)
        self.calls += 1
        v = self.script[i]
        if v == "raise":
            raise IOError("i2c nack")
        return int(v)


@pytest.fixture
def rig():
    k = ReflexKernel.from_config_path(
        RK / "configs" / "sim_only.yaml",
        overrides={
            "perception": {
                "enabled_sensors": ["hardware"],
                "hardware": {"enabled": True, "fail_open": True},
                "simulation": {"auto_events": False, "interactive": False},
            },
            "kernel": {"tick_rate_hz": 1000},
        },
    )
    coh = Coherence.attach(k)
    k.start()
    try:
        yield k, coh
    finally:
        k.stop()


def _bind(k, bus) -> HardwareSensorReader:
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    k.perception.get("hardware").bind_backend(rd)
    return rd


def _ticks(k, coh, n: int):
    out = []
    for _ in range(n):
        k.step()
        r = k.last_residuals[0]
        c = coh.last_frame.channels[0]
        assert coh.last_frame.tick == k.state.tick
        out.append((r.state, r.reason, r.polls_missed, c.absence_noticed))
    return out


def test_transient_read_error_reconnects_and_never_latches(rig):
    k, coh = rig
    # connect read, poll 1 read, poll 2 read RAISES, reconnect read ok, poll 3 read ok ...
    bus = ScriptBus([0, 9000, "raise", 0, 9000])
    rd = _bind(k, bus)
    out = _ticks(k, coh, 3)
    assert out == [
        (S.PRESENT, None, 0, False),
        (S.FAULT, R.READ_ERROR, 0, False),
        (S.PRESENT, None, 0, False),
    ]
    assert rd.connected


def test_persistent_failure_latches_then_absence_at_five(rig):
    k, coh = rig
    bus = ScriptBus([0, 9000, "raise"])  # dead from poll 2 on; the reconnect read fails too
    rd = _bind(k, bus)
    out = _ticks(k, coh, 7)
    assert out[0] == (S.PRESENT, None, 0, False)
    assert out[1] == (S.FAULT, R.READ_ERROR, 0, False)  # the failing poll itself is not missing
    assert out[2:] == [(S.NOT_REACHED, R.NOT_CONNECTED, n, n >= 5) for n in (1, 2, 3, 4, 5)]
    assert not rd.connected


def test_repeated_transient_errors_stay_fault_and_never_absent(rig):
    k, coh = rig
    bus = ScriptBus([0] + ["raise", 0] * 12)  # every poll's read raises; every reconnect succeeds
    rd = _bind(k, bus)
    out = _ticks(k, coh, 10)
    assert out == [(S.FAULT, R.READ_ERROR, 0, False)] * 10
    assert rd.connected


def test_reconnect_is_one_attempt_on_the_same_injected_bus():
    bus = ScriptBus([0, "raise", "raise"])
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    with pytest.raises(IOError):
        rd.read_all()
    assert bus.calls == 3  # connect, the failing read, exactly one reconnect read
    assert not rd.connected
    with pytest.raises(RuntimeError):
        rd.read_all()  # latched: no hidden retries on later polls
    assert bus.calls == 3


class _FakeSMBus:
    opened: List[int] = []
    touched: List[int] = []
    fail_reads = 0

    def __init__(self, bus_id: int) -> None:
        _FakeSMBus.opened.append(bus_id)
        self.closed = False

    def write_i2c_block_data(self, addr, reg, data):
        _FakeSMBus.touched.append(addr)

    def read_i2c_block_data(self, addr, reg, n):
        _FakeSMBus.touched.append(addr)
        if _FakeSMBus.fail_reads > 0:
            _FakeSMBus.fail_reads -= 1
            raise IOError("nack")
        return [0x10, 0x00]

    def close(self):
        self.closed = True


def test_live_reconnect_reopens_only_the_declared_bus_and_address(monkeypatch):
    monkeypatch.setitem(sys.modules, "smbus2", types.SimpleNamespace(SMBus=_FakeSMBus))
    monkeypatch.setattr("reflexkernel.abstraction.hardware.time.sleep", lambda s: None)
    _FakeSMBus.opened, _FakeSMBus.touched, _FakeSMBus.fail_reads = [], [], 0
    rd = HardwareSensorReader({"i2c_bus": 1, "i2c_address": ADS1115_ADDR})
    assert rd.connect()  # live path
    first = rd._bus._smbus
    assert rd.read_all()["fsr"][0] > 0
    _FakeSMBus.fail_reads = 1  # one NACK, then the chip answers again
    with pytest.raises(IOError):
        rd.read_all()
    assert rd.connected and first.closed and rd._bus._smbus is not first
    assert set(_FakeSMBus.touched) == {ADS1115_ADDR}  # never another address: no scan
    assert set(_FakeSMBus.opened) == {1}
    _FakeSMBus.fail_reads = 2  # NACK and the reopen fails too: latch
    with pytest.raises(IOError):
        rd.read_all()
    assert not rd.connected
    assert set(_FakeSMBus.touched) == {ADS1115_ADDR}
