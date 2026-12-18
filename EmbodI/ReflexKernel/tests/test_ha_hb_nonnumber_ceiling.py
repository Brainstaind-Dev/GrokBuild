"""
H-a + H-b (+ H-d / H-e alignment), sim only. Approved by Bob 2026-12-18 (Crosstalk main a970b93,
papers/2026-12-16-madwizard-the-sealed-run-holds-the-bench.md; shapes from 12-14 and 12-15).

H-a (R154): a non-number is not a reading. NaN and +/-inf at Tick-Door / Pad-Read are FAULT /
INVALID_READING: never full touch, never 0.0, never QUIET, and they do not move polls_missed.
H-b: the top belongs to the seat. A count at or above the seat's witnessed ceiling is marked
clipped ("at or above, more unknown"), never a measured maximum. No ceiling is witnessed by
default, and no count or voltage is chosen here. Every ceiling below is an EXAMPLE FIXTURE VALUE.
H-c: the felt path is unchanged, +/-inf included (the legacy clamped unit stays what it reads).

Fixture buses and bench injects only. Green says the software keeps these shapes. It says nothing
about a real organ, ACK, or flesh. Fake is not flesh.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from reflexkernel.abstraction.hardware import FakeAIN0Bus, HardwareSensorReader, _adc_unit_or_none, adc_to_unit
from reflexkernel.coherence import ChannelCoherence, Coherence, fuse
from reflexkernel.kernel import ReflexKernel
t1 = importlib.import_module("reflexkernel.perception.extract_tier1")
from reflexkernel.perception.ceiling_sitting import CeilingSitting, describe_full_press
from reflexkernel.perception.hardware_sensor import HardwareSensor
from reflexkernel.types import Residual, ResidualReason as R, ResidualState as S

RK = Path(__file__).resolve().parents[1]
SRC = RK / "src" / "reflexkernel"
GB_ROOT = RK.parents[1]
DRIVER = Path(__file__).resolve().with_name("g1_felt_trace.py")
BASE_SHA = "a084a8037c3a3a35af65126e3183876ef4b8bf12"  # GrokBuild master this slice was cut from

INF = float("inf")
NON_NUMBERS = [INF, -INF, float("nan")]
IDS = ["+inf", "-inf", "nan"]
CFG = 0x42A3
EXAMPLE_PRESS = [26010, 26040, 26025]  # EXAMPLE FIXTURE VALUES for a witnessed full press, not Bob's numbers
EXAMPLE_CEILING = 26010


# ----------------------------------------------------------------------------- fixtures


class Packet:
    """Sensor-level backend returning whatever packet the test sets."""

    connected = True

    def __init__(self, packet: Dict[str, Any]) -> None:
        self.packet = packet

    def read_all(self) -> Dict[str, Any]:
        return dict(self.packet)


class RawBus:
    """Chip-level bus under a real HardwareSensorReader; may hand back a non-number."""

    def __init__(self, value: Any, config_word: Optional[int] = CFG) -> None:
        self.value = value
        self.config_word = config_word

    def read_ain0(self) -> Any:
        return self.value


class Down:
    connected = False


def _seat(backend: Any = None) -> tuple[HardwareSensor, List[Any]]:
    s = HardwareSensor({"fail_open": True})
    cache: List[Any] = []
    s.bind_feel_cache(lambda sens: cache.clear() or cache.extend(sens))
    s.start()
    if backend is not None:
        s.bind_backend(backend)
    return s, cache


def _reader_seat(bus: Any) -> tuple[HardwareSensor, List[Any]]:
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    return _seat(rd)


def _fault(r: Residual) -> None:
    assert (r.state, r.reason) == (S.FAULT, R.INVALID_READING)
    assert r.force is None  # no magnitude: never full touch, never 0.0
    assert r.state not in (S.PRESENT, S.QUIET)
    assert r.raw_counts is None and r.config_word is None
    assert r.clipped is False


def _press() -> CeilingSitting:
    return describe_full_press(EXAMPLE_PRESS, config_word=CFG, witnessed_by="fixture (sim)")


# ----------------------------------------------------------------------------- H-a: extract_tier1


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_extract_tier1_emits_no_touch_for_a_non_number(v):
    assert t1.extract_tier1({"fsr": [v, 0.0, 0.0, 0.0]}) == []
    assert t1.extract_tier1({"fsr": [0.0, v, 0.0, 0.0]}) == []  # any channel


@pytest.mark.parametrize("v", [INF, -INF], ids=["+inf", "-inf"])
def test_ha_extract_tier1_non_number_afterglow_is_not_a_lingering_touch(v):
    assert t1.extract_tier1({"fsr": [0.0, 0.0, 0.0, 0.0], "afterglow": v}) == []


def test_ha_extract_tier1_finite_reads_unchanged():
    stims = t1.extract_tier1({"fsr": [0.4, 0.0, 0.0, 0.0]})
    assert len(stims) == 1 and stims[0].data["value"] == 0.4
    assert t1.extract_tier1({"fsr": [4.3, 0.0, 0.0, 0.0]})[0].data["value"] == 1.0  # finite out-of-range still saturates
    glow = t1.extract_tier1({"fsr": [0.0, 0.0, 0.0, 0.0], "afterglow": 0.4})
    assert len(glow) == 1


def test_ha_fsr_to_unit_keeps_the_legacy_clamp_for_the_felt_path():
    # H-c: fsr_to_unit feeds _feel_from_raw; its clamp is left as it was.
    assert t1.fsr_to_unit(INF) == 1.0 and t1.fsr_to_unit(-INF) == 0.0 and t1.fsr_to_unit(float("nan")) is None


# ----------------------------------------------------------------------------- H-a: Pad-Read reader


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_adc_unit_or_none_rejects_non_numbers(v):
    assert _adc_unit_or_none(v) is None


def test_ha_adc_unit_or_none_finite_unchanged():
    assert _adc_unit_or_none(32767) == 1.0 and _adc_unit_or_none(40000) == 1.0
    assert _adc_unit_or_none(-5) == 0.0 and _adc_unit_or_none(16383.5) == pytest.approx(0.5)
    assert adc_to_unit("junk") == 0.0 and adc_to_unit(float("nan")) == 0.0


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_reader_packet_marks_non_number_invalid_and_tick_door_records_fault(v):
    bus = RawBus(v)
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    p = rd.read_all()
    assert p.get("fsr_invalid") is True
    assert "raw_counts" not in p
    s, _ = _seat(rd)
    stims = s.poll()
    _fault(s.last_records[0])
    assert stims == []


@pytest.mark.parametrize("v,legacy", [(INF, 1.0), (-INF, 0.0), (float("nan"), 0.0)], ids=IDS)
def test_hc_reader_legacy_fsr_for_non_numbers_is_unchanged(v, legacy):
    rd = HardwareSensorReader({})
    assert rd.connect(RawBus(v))
    assert rd.read_all()["fsr"][0] == legacy


# ----------------------------------------------------------------------------- H-a: Tick-Door records


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_force_raw_non_number_is_fault_invalid_reading(v):
    s, _ = _seat()
    s.force_raw({"fsr": [v, 0.0, 0.0, 0.0]})
    stims = s.poll()
    _fault(s.last_records[0])
    assert stims == []


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_backend_packet_non_number_is_fault_invalid_reading(v):
    s, _ = _seat(Packet({"fsr": [v, 0.0, 0.0, 0.0], "raw_counts": 5, "config_word": CFG}))
    stims = s.poll()
    _fault(s.last_records[0])
    assert stims == []


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_kernel_step_records_non_number_as_fault(v):
    k = ReflexKernel.from_config_path(
        RK / "configs" / "sim_only.yaml",
        overrides={
            "perception": {"enabled_sensors": ["hardware"], "hardware": {"enabled": True, "fail_open": True},
                           "simulation": {"auto_events": False, "interactive": False}},
            "kernel": {"tick_rate_hz": 1000},
        },
    )
    hw = k.perception.get("hardware")
    hw.bind_backend(Packet({"fsr": [v, 0.0, 0.0, 0.0]}))
    k.start()
    try:
        k.step()
        _fault(k.last_residuals[0])
    finally:
        k.stop()


def test_ha_force_raw_clearing_or_a_finite_inject_recovers():
    s, _ = _seat()
    s.force_raw({"fsr": [INF, 0, 0, 0]})
    s.poll()
    _fault(s.last_records[0])
    s.force_raw({"fsr": [0.4, 0, 0, 0]})
    assert len(s.poll()) == 1 and s.last_records[0].state is S.PRESENT


# ----------------------------------------------------------------------------- H-a: polls_missed


@pytest.mark.parametrize("v", NON_NUMBERS, ids=IDS)
def test_ha_invalid_reading_does_not_increment_polls_missed(v):
    # From a clean seat: stays 0 (a fault is not missing).
    s, _ = _seat(Packet({"fsr": [v, 0, 0, 0]}))
    s.poll()
    assert s.last_records[0].polls_missed == 0
    # After missed polls: a fault ends the missing run exactly as NaN did before (reset to 0, never +1).
    be = Packet({"fsr": [0.0, 0, 0, 0]})
    s2, _ = _seat(be)
    s2.bind_backend(Down())
    for _ in range(3):
        s2.poll()
    assert s2.last_records[0].state is S.NOT_REACHED and s2.last_records[0].polls_missed == 3
    s2.bind_backend(be)
    be.packet = {"fsr": [v, 0, 0, 0]}
    s2.poll()
    _fault(s2.last_records[0])
    assert s2.last_records[0].polls_missed == 0


# ----------------------------------------------------------------------------- H-b: ceiling sitting


def test_hb_ceiling_is_unset_by_default_and_no_number_is_in_the_source():
    s, _ = _seat()
    assert s.ceiling_sitting is None
    for name in ("perception/ceiling_sitting.py", "perception/hardware_sensor.py", "types.py", "coherence.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        assert not re.search(r"ceiling\s*[:=]\s*-?\d", text), name  # no hardcoded ceiling count
    f = {x.name: x for x in dataclasses.fields(Residual)}
    assert f["clipped"].default is False
    assert {x.name: x for x in dataclasses.fields(ChannelCoherence)}["clipped"].default is False


@pytest.mark.parametrize("bad", [dict(reads=[]), dict(reads=[1, 2.5]), dict(reads=[True]), dict(witnessed_by=" "),
                                 dict(config_word=None), dict(config_word=True)])
def test_hb_a_ceiling_sitting_needs_reads_a_witness_and_a_config_word(bad):
    kw: Dict[str, Any] = dict(reads=EXAMPLE_PRESS, config_word=CFG, witnessed_by="fixture")
    kw.update(bad)
    with pytest.raises(ValueError):
        describe_full_press(**kw)


def test_hb_set_ceiling_sitting_rejects_a_bare_number_and_none_forgets():
    s, _ = _seat()
    with pytest.raises(TypeError):
        s.set_ceiling_sitting(EXAMPLE_CEILING)  # type: ignore[arg-type]
    s.set_ceiling_sitting(_press())
    assert s.ceiling_sitting is not None
    s.set_ceiling_sitting(None)
    assert s.ceiling_sitting is None


def test_hb_sheet_keeps_every_read_and_takes_the_lowest_as_the_ceiling():
    c = _press()
    assert c.reads == tuple(EXAMPLE_PRESS) and c.ceiling == min(EXAMPLE_PRESS) == EXAMPLE_CEILING
    assert c.config_word == CFG


# ----------------------------------------------------------------------------- H-b: clipped mark


@pytest.mark.parametrize("count", [-32768, -3, 0, 25780, EXAMPLE_CEILING, 32767])
def test_hb_ceiling_unset_never_clipped(count):
    bus = FakeAIN0Bus(count, config_word=CFG)
    s, _ = _reader_seat(bus)
    s.poll()
    assert s.last_records[0].clipped is False
    assert all(r.clipped is False for r in s.last_records)


@pytest.mark.parametrize("count,state", [(EXAMPLE_CEILING, S.PRESENT), (26040, S.PRESENT), (32767, S.PRESENT)])
def test_hb_at_or_above_ceiling_with_matching_word_is_clipped(count, state):
    bus = FakeAIN0Bus(count, config_word=CFG)
    s, _ = _reader_seat(bus)
    s.set_ceiling_sitting(_press())
    stims = s.poll()
    r = s.last_records[0]
    assert r.state is state and r.raw_counts == count and r.config_word == CFG
    assert r.clipped is True
    assert len(stims) == 1  # record only: the stimulus path is not changed by the mark


def test_hb_quiet_is_an_answered_state_too():
    # A ceiling sitting below zero is not physical, but QUIET is answered; the rule is about answers.
    bus = FakeAIN0Bus(0, config_word=CFG)
    s, _ = _reader_seat(bus)
    s.set_ceiling_sitting(describe_full_press([-1, 0], config_word=CFG, witnessed_by="fixture (sim)"))
    s.poll()
    r = s.last_records[0]
    assert r.state is S.QUIET and r.clipped is True


@pytest.mark.parametrize("count", [EXAMPLE_CEILING - 1, 25780, 0, -3])
def test_hb_below_ceiling_is_not_clipped(count):
    bus = FakeAIN0Bus(count, config_word=CFG)
    s, _ = _reader_seat(bus)
    s.set_ceiling_sitting(_press())
    s.poll()
    assert s.last_records[0].clipped is False


@pytest.mark.parametrize("word", [0xC383, None])
def test_hb_config_word_mismatch_is_not_clipped(word):
    bus = FakeAIN0Bus(32767, config_word=word)
    s, _ = _reader_seat(bus)
    s.set_ceiling_sitting(_press())
    s.poll()
    r = s.last_records[0]
    assert r.state is S.PRESENT and r.clipped is False


def test_hb_answered_read_without_raw_counts_is_not_clipped():
    s, _ = _seat()
    s.force_raw({"fsr": [1.0, 0, 0, 0]})  # bench unit inject: no counts, no config word
    s.set_ceiling_sitting(_press())
    s.poll()
    r = s.last_records[0]
    assert r.state is S.PRESENT and r.raw_counts is None and r.clipped is False


def test_hb_non_answered_states_are_not_clipped():
    bus = FakeAIN0Bus(32767, config_word=CFG)
    s, _ = _reader_seat(bus)
    s.set_ceiling_sitting(_press())
    s.poll()
    assert s.last_records[0].clipped is True
    assert all(r.state is S.NOT_THERE and r.clipped is False for r in s.last_records[1:])  # channels 1-3

    # FAULT: invalid reading, even if the packet claims a count at the top
    f, _ = _seat(Packet({"fsr": [INF, 0, 0, 0], "raw_counts": 32767, "config_word": CFG}))
    f.set_ceiling_sitting(_press())
    f.poll()
    assert f.last_records[0].state is S.FAULT and f.last_records[0].clipped is False

    class Boom:
        connected = True

        def read_all(self):
            raise IOError("bus down")

    b, _ = _seat(Boom())
    b.set_ceiling_sitting(_press())
    b.poll()
    assert (b.last_records[0].state, b.last_records[0].reason) == (S.FAULT, R.READ_ERROR)
    assert b.last_records[0].clipped is False

    n, _ = _seat(Down())
    n.set_ceiling_sitting(_press())
    n.poll()
    assert n.last_records[0].state is S.NOT_REACHED and n.last_records[0].clipped is False

    t, _ = _seat(None)
    t.set_ceiling_sitting(_press())
    t.poll()
    assert t.last_records[0].state is S.NOT_THERE and t.last_records[0].clipped is False


def test_hb_residual_refuses_clipped_without_an_answered_count():
    kw = dict(stage_id="hardware", channel=0, site="torso_front", afterglow=None, afterglow_basis=None, t_read=0.0)
    with pytest.raises(ValueError):
        Residual(state=S.FAULT, reason=R.INVALID_READING, force=None, clipped=True, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.PRESENT, reason=None, force=1.0, clipped=True, **kw)  # no raw count
    with pytest.raises(ValueError):
        Residual(state=S.PRESENT, reason=None, force=1.0, raw_counts=5, clipped=1, **kw)  # not a bool
    ok = Residual(state=S.PRESENT, reason=None, force=1.0, raw_counts=5, config_word=CFG, clipped=True, **kw)
    assert ok.clipped is True


# ----------------------------------------------------------------------------- H-d / H-e: Coherence carries it


def _kernel_rig():
    k = ReflexKernel.from_config_path(
        RK / "configs" / "sim_only.yaml",
        overrides={
            "perception": {"enabled_sensors": ["hardware"], "hardware": {"enabled": True, "fail_open": True},
                           "simulation": {"auto_events": False, "interactive": False}},
            "kernel": {"tick_rate_hz": 1000},
        },
    )
    hw = k.perception.get("hardware")
    bus = FakeAIN0Bus(0, config_word=CFG)
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    hw.bind_backend(rd)
    return k, hw, bus


def test_hd_coherence_carries_clipped_on_the_same_tick():
    k, hw, bus = _kernel_rig()
    coh = Coherence.attach(k)  # edges unset, as by default
    k.start()
    try:
        bus.ain0 = 32767
        k.step()
        assert coh.last_frame.channels[0].clipped is False  # ceiling unset
        hw.set_ceiling_sitting(_press())
        k.step()
        c = coh.last_frame.channels[0]
        assert c.clipped is True and c.state is S.PRESENT
        assert all(ch.clipped is False for ch in coh.last_frame.channels[1:])
        bus.ain0 = 100
        k.step()
        assert coh.last_frame.channels[0].clipped is False
    finally:
        k.stop()


def test_hd_clipped_is_independent_of_tier_and_edges():
    r = Residual(stage_id="hardware", channel=0, site="torso_front", state=S.PRESENT, reason=None, force=0.8,
                 afterglow=None, afterglow_basis=None, t_read=0.0, raw_counts=26010, config_word=CFG, clipped=True)
    c = fuse(1, [r]).channels[0]
    assert c.clipped is True  # carried even when the tier is UNKNOWN (no witnessed rest, edges unset)


def test_hd_he_no_harm_anywhere_and_clipped_is_the_only_addition():
    names = {f.name for f in dataclasses.fields(ChannelCoherence)} | {f.name for f in dataclasses.fields(Residual)}
    assert not any(re.search(r"harm|hurt|pain|damage|injur|nocicep", n, re.I) for n in names), names
    base_channel = {"stage_id", "channel", "site", "state", "reason", "polls_missed", "absence_noticed", "tick",
                    "seq", "t_read", "tier", "departure", "direction", "touch_excess"}
    assert {f.name for f in dataclasses.fields(ChannelCoherence)} == base_channel | {"clipped"}
    for name in ("coherence.py", "types.py", "perception/hardware_sensor.py", "perception/ceiling_sitting.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
        assert not re.search(r"harm|hurt|pain|nocicep", code, re.I), name


# ----------------------------------------------------------------------------- H-c: felt path unchanged vs base


def _base_tree(tmp: Path) -> Path:
    import tarfile
    import io

    archive = subprocess.run(["git", "archive", BASE_SHA, "--", "EmbodI", "SensoryCortex"], cwd=GB_ROOT,
                             check=True, stdout=subprocess.PIPE).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(tmp)
    return tmp / "EmbodI" / "ReflexKernel"


def _run_driver(root: Path, out: Path) -> Dict[str, Any]:
    env = dict(os.environ, PYTHONPATH=str(root / "src") + os.pathsep + str(GB_ROOT))
    env.pop("G1_RK_ROOT", None)
    subprocess.run([sys.executable, str(DRIVER), str(out)], cwd=root, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8"))


def _felt(d: Dict[str, Any]) -> str:
    keep = {k: v for k, v in d.items() if "felt" in k or k.startswith("sensor")}
    return json.dumps(keep, sort_keys=True)


def test_hc_g1_felt_trace_identical_to_base(tmp_path):
    try:
        base = _base_tree(tmp_path / "base")
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip("base commit not available in this checkout")
    a = _run_driver(base, tmp_path / "base.json")
    b = _run_driver(RK, tmp_path / "work.json")
    assert _felt(a) == _felt(b)


INF_PROBE = r'''
import json, sys, math
sys.path[:0] = [sys.argv[1], sys.argv[2], str(__import__("pathlib").Path(sys.argv[1]).parents[0])] + sys.path
import tests.g1_felt_trace as g
g._patch_clocks()
from reflexkernel.perception.hardware_sensor import HardwareSensor
from reflexkernel.abstraction.hardware import HardwareSensorReader

INF = float("inf")
NAN = float("nan")
out = []

def leg(steps, force=False, reader=False):
    cache = []
    s = HardwareSensor({"fail_open": True, "afterglow_tau_s": 35.0})
    s.bind_feel_cache(lambda sens: cache.clear() or cache.extend(sens))
    s.start()
    be = None
    bus = None
    if reader:
        class B:
            config_word = 0x42A3
            v = 0
            def read_ain0(self):
                return self.v
        bus = B()
        rd = HardwareSensorReader({})
        assert rd.connect(bus)
        s.bind_backend(rd)
    elif not force:
        class P:
            connected = True
            p = {"fsr": [0.0, 0, 0, 0]}
            def read_all(self):
                return dict(self.p)
        be = P()
        s.bind_backend(be)
    rows = []
    for dt, v in steps:
        g.CLOCK.advance(dt)
        if reader:
            bus.v = v
        elif force:
            s.force_raw({"fsr": [v, 0, 0, 0]})
        else:
            be.p = {"fsr": [v, 0, 0, 0]}
        stims = s.poll()
        rows.append({"felt": g._ser(cache), "stims": [dict(x.data) for x in stims]})
    out.append(rows)

seq = [(1, 0.5), (1, INF), (2, INF), (1, 0.0), (1, 0.5), (1, -INF), (2, -INF), (1, NAN), (1, 0.3), (40, 0.0)]
leg(seq)
leg(seq, force=True)
leg([(1, 12000), (1, INF), (2, INF), (1, -INF), (1, NAN), (1, 5000)])
leg([(1, 12000), (1, INF), (2, INF), (1, -INF), (1, NAN), (1, 5000)], reader=True)
print(json.dumps(out, sort_keys=True))
'''


def test_hc_felt_output_for_non_numbers_identical_to_base(tmp_path):
    try:
        base = _base_tree(tmp_path / "base")
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip("base commit not available in this checkout")
    probe = tmp_path / "probe.py"
    probe.write_text(INF_PROBE, encoding="utf-8")
    res = []
    for root in (base, RK):
        cp = subprocess.run([sys.executable, str(probe), str(root / "src"), str(GB_ROOT)], cwd=root,
                            check=True, stdout=subprocess.PIPE, text=True)
        res.append(json.loads(cp.stdout))
    felt = lambda rows: [[step["felt"] for step in leg] for leg in rows]
    assert felt(res[0]) == felt(res[1])
    # and the record-side change is real: +inf no longer yields a touch stimulus
    assert res[0][0][1]["stims"] and res[1][0][1]["stims"] == []
