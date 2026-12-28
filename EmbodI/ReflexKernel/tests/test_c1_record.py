"""
C1-record (sim only): a failed read is recorded as a failed read, not as a physical 0.0.

Checks c1, c2, c4, c5 come from the residual contract sketch v0.3 (Appendix C) as held in
Crosstalk papers/2026-12-08-madwizard-c1-record-not-feel.md. Guard g1: the felt output is
identical before and after the fix, replayed from the base commit on one fixed trace.

Fixture buses only. Green says the software keeps the states apart. It says nothing about a
real organ, the ADS1115 ACK, or flesh. Fake is not flesh.

Regenerate the sensor-level golden (only from the BASE commit, never from the fixed tree):
  git archive BASE_SHA -- EmbodI SensoryCortex | tar -x -C <dir>
  cd <dir>/EmbodI/ReflexKernel && G1_RK_ROOT= PYTHONPATH=src python tests/g1_felt_trace.py out.json
"""

from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from reflexkernel.abstraction.hardware import (
    FakeAIN0Bus,
    HardwareSensorReader,
    adc_to_unit,
)
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.hardware_sensor import HardwareSensor
from reflexkernel.types import Residual, ResidualReason as R, ResidualState as S

BASE_SHA = "f9818ced0dd39d528946a19a17681bf4edc0fb6a"  # GrokBuild master the slice was cut from
RK = Path(__file__).resolve().parents[1]
GB_ROOT = Path(__file__).resolve().parents[3]
DRIVER = Path(__file__).resolve().with_name("g1_felt_trace.py")
GOLDEN = Path(__file__).resolve().with_name("fixtures") / "g1_felt_baseline.json"


# ----------------------------------------------------------------------------- fixtures


class Calm:
    connected = True

    def read_all(self) -> Dict[str, Any]:
        return {"fsr": [0.0, 0, 0, 0]}


class NotConnected:
    connected = False


class Boom:
    connected = True

    def read_all(self) -> Dict[str, Any]:
        raise IOError("bus down")


class Switch:
    """Backend whose next answer the test chooses."""

    connected = True

    def __init__(self) -> None:
        self.mode: Any = ("ok", 0.0)

    def read_all(self) -> Dict[str, Any]:
        if self.mode[0] == "raise":
            raise IOError("bus down")
        return {"fsr": [float(self.mode[1]), 0.0, 0.0, 0.0]}


class JunkBus:
    """Chip-level bus under a real HardwareSensorReader. value may be a count, garbage, or "raise"."""

    def __init__(self, value: Any = 0) -> None:
        self.value = value

    def read_ain0(self) -> Any:
        if self.value == "raise":
            raise IOError("i2c nack")
        return self.value


def _seat(backend: Any = None, **cfg: Any) -> HardwareSensor:
    s = HardwareSensor({"fail_open": True, **cfg})
    s.start()
    if backend is not None:
        s.bind_backend(backend)
    return s


def _ch(s: HardwareSensor, i: int = 0) -> Residual:
    return s.last_records[i]


def _kv(r: Residual) -> tuple:
    return (r.state, r.reason)


def _physical_zero(stims: List[Any]) -> bool:
    return any(
        (x.data or {}).get("source_path") == "physical" and (x.data or {}).get("value") == 0.0
        for x in stims
    )


# ----------------------------------------------------------------------------- residual type


def test_residual_refuses_to_carry_a_magnitude_without_an_answer():
    kw = dict(stage_id="hardware", channel=0, site="torso_front", t_read=0.0)
    with pytest.raises(ValueError):
        Residual(state=S.FAULT, reason=R.READ_ERROR, force=0.0, afterglow=None, afterglow_basis=None, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.NOT_REACHED, reason=None, force=None, afterglow=None, afterglow_basis=None, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.QUIET, reason=None, force=None, afterglow=None, afterglow_basis=None, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.QUIET, reason=R.READ_ERROR, force=0.0, afterglow=None, afterglow_basis=None, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.QUIET, reason=None, force=0.0, afterglow=0.3, afterglow_basis=None, **kw)


# ----------------------------------------------------------------------------- c1


def test_c1_probe1_four_situations_are_four_different_records():
    seats = {
        "no_backend": _seat(None),
        "not_connected": _seat(NotConnected()),
        "read_raises": _seat(Boom()),
        "calm_zero": _seat(Calm()),
    }
    for s in seats.values():
        assert s.poll() == []  # the Stimulus lane is still silent for all four ...
    got = {n: _ch(s) for n, s in seats.items()}  # ... the record is not
    assert _kv(got["no_backend"]) == (S.NOT_THERE, R.NOT_ENUMERATED)
    assert _kv(got["not_connected"]) == (S.NOT_REACHED, R.NOT_CONNECTED)
    assert _kv(got["read_raises"]) == (S.FAULT, R.READ_ERROR)  # Bob 12-12: a read error is not missing
    assert _kv(got["calm_zero"]) == (S.QUIET, None)
    assert got["calm_zero"].force == 0.0  # a real zero
    for n in ("no_backend", "not_connected", "read_raises"):
        assert got[n].force is None, n
    assert [got[n].polls_missed for n in seats] == [0, 1, 0, 0]
    assert len({_kv(r) for r in got.values()}) == 4
    assert all(len(s.last_records) == 4 for s in seats.values())


def test_c1_empty_answer_from_a_connected_backend_is_not_a_zero():
    class Empty:
        connected = True

        def read_all(self) -> Dict[str, Any]:
            return {}

    s = _seat(Empty())
    assert s.poll() == []
    assert _kv(_ch(s)) == (S.FAULT, R.INVALID_READING)


def test_c1_non_fail_open_still_raises():
    s = HardwareSensor({"fail_open": False})
    s.start()
    s.bind_backend(Boom())
    with pytest.raises(IOError):
        s.poll()


# ----------------------------------------------------------------------------- c2


def test_c2_press_then_backend_raises_no_physical_zero_and_glow_on_the_slow_lane():
    be = Switch()
    s = _seat(be, afterglow_tau_s=35.0)
    be.mode = ("ok", 0.5)
    press = s.poll()
    assert press and press[0].data["value"] == 0.5
    assert _kv(_ch(s)) == (S.PRESENT, None) and _ch(s).force == 0.5
    assert _ch(s).afterglow == 0.5 and _ch(s).afterglow_basis is S.PRESENT

    be.mode = ("raise",)
    for _ in range(3):  # consecutive failures
        time.sleep(0.01)
        out = s.poll()
        assert out == [], "a failed read must not reach the kernel as a Stimulus"
        assert not _physical_zero(out)
        r = _ch(s)
        assert _kv(r) == (S.FAULT, R.READ_ERROR) and r.polls_missed == 0
        assert r.force is None
        assert r.afterglow is not None and 0.0 < r.afterglow <= 0.5
        assert r.afterglow_basis is S.FAULT


def test_c2_afterglow_math_is_untouched_by_failures():
    be = Switch()
    tau = 35.0
    s = _seat(be, afterglow_tau_s=tau)
    be.mode = ("ok", 0.8)
    s.poll()
    be.mode = ("raise",)
    s._afterglow_ts = time.perf_counter() - 20.0
    s.poll()
    glow = _ch(s).afterglow
    assert glow is not None
    assert abs(glow - 0.8 * math.exp(-20.0 / tau)) < 1e-3  # instant attack, exponential release
    assert glow == s._afterglow


def test_c2_recovery_after_failure_answers_again():
    be = Switch()
    s = _seat(be)
    be.mode = ("ok", 0.4)
    s.poll()
    be.mode = ("raise",)
    s.poll()
    be.mode = ("ok", 0.0)
    out = s.poll()
    assert _kv(_ch(s)) == (S.QUIET, None) and _ch(s).force == 0.0
    assert _ch(s).afterglow_basis is S.PRESENT  # the glow still comes from the press, not the failure
    assert out and out[0].data["value"] == 0.0  # an ANSWERED zero with glow is still a physical stimulus


def test_c2_through_the_kernel_no_physical_zero_reaches_reflex_core():
    k = ReflexKernel.from_config_path(
        RK / "configs" / "sim_only.yaml",
        overrides={
            "perception": {
                "enabled_sensors": ["hardware"],
                "hardware": {"enabled": True, "fail_open": True},
                "simulation": {"auto_events": False, "interactive": False},
            }
        },
    )
    hw = k.perception.get("hardware")
    bus = JunkBus(25780)
    reader = HardwareSensorReader({})
    assert reader.connect(bus)
    hw.bind_backend(reader)
    seen: List[List[Any]] = []
    orig = k.reflex_core.react

    def react(stimuli, ctx):
        seen.append(list(stimuli))
        return orig(stimuli, ctx)

    k.reflex_core.react = react
    k.start()
    try:
        k.step()  # press
        assert any((x.data or {}).get("value", 0) > 0 for x in seen[-1])
        bus.value = "raise"
        got = []
        for _ in range(2):
            k.step()
            assert not any(_physical_zero([x]) for x in seen[-1])
            assert _ch(hw).force is None
            got.append((_ch(hw).state, _ch(hw).reason, _ch(hw).polls_missed))
        # the real reader drops its link after a raised read, so the second poll is NOT_CONNECTED
        assert got == [(S.FAULT, R.READ_ERROR, 0), (S.NOT_REACHED, R.NOT_CONNECTED, 1)]
    finally:
        k.stop()


# ----------------------------------------------------------------------------- c4


def test_c4_live_shaped_read_all_channels_1_to_3_are_absent_not_zero():
    bus = FakeAIN0Bus(ain0=12000)
    reader = HardwareSensorReader({})
    assert reader.connect(bus)
    raw = reader.read_all()
    assert raw["fsr"][1:] == [0.0, 0.0, 0.0]  # the raw Pad-Read packet shape stays
    s = _seat(reader)
    out = s.poll()
    assert out and _kv(_ch(s)) == (S.PRESENT, None)
    for i in (1, 2, 3):
        r = _ch(s, i)
        assert (r.channel, r.state, r.reason) == (i, S.NOT_THERE, R.CHANNEL_ABSENT)
        assert r.force is None and r.afterglow is None


@pytest.mark.parametrize("backend", [None, NotConnected(), Boom(), Calm()])
def test_c4_channel_absence_does_not_depend_on_whether_channel_0_answered(backend):
    s = _seat(backend)
    s.poll()
    assert [(r.state, r.reason) for r in s.last_records[1:]] == [(S.NOT_THERE, R.CHANNEL_ABSENT)] * 3


# ----------------------------------------------------------------------------- c5


def test_c5_force_raw_nan_is_invalid_not_zero_and_not_quiet():
    s = _seat(None, afterglow_tau_s=35.0)
    s.force_raw({"fsr": [0.6, 0, 0, 0]})
    s.poll()
    s.force_raw({"fsr": [float("nan"), 0, 0, 0]})
    out = s.poll()
    assert out == []  # glow remains, but no fabricated physical 0.0
    r = _ch(s)
    assert _kv(r) == (S.FAULT, R.INVALID_READING) and r.force is None
    assert r.afterglow is not None and r.afterglow_basis is S.FAULT
    s.force_raw({"fsr": [0.0, 0, 0, 0]})  # a real zero is still a real zero
    s.poll()
    assert _kv(_ch(s)) == (S.QUIET, None)


@pytest.mark.parametrize("garbage", ["no_fsr_key", "string", "none_value", "empty_list"])
def test_c5_garbage_packets_are_invalid(garbage):
    packets = {
        "no_fsr_key": {"mpu": {"accel": [0.0, 0.0, 1.0]}},
        "string": {"fsr": ["garbage", 0, 0, 0]},
        "none_value": {"fsr": [None, 0, 0, 0]},
        "empty_list": {"fsr": []},
    }

    class B:
        connected = True

        def read_all(self) -> Dict[str, Any]:
            return packets[garbage]

    s = _seat(B())
    assert s.poll() == []
    assert _kv(_ch(s)) == (S.FAULT, R.INVALID_READING) and _ch(s).force is None


@pytest.mark.parametrize("junk", [float("nan"), "junk", None, b"x"])
def test_c5_adc_garbage_through_the_real_reader_is_invalid_not_zero(junk):
    bus = JunkBus(1000)
    reader = HardwareSensorReader({})
    assert reader.connect(bus)
    s = _seat(reader)
    s.poll()
    assert _kv(_ch(s)) == (S.PRESENT, None)
    bus.value = junk
    raw = reader.read_all()
    assert raw["fsr"][0] == 0.0 and raw["fsr_invalid"] is True  # legacy packet value kept, flagged
    out = s.poll()
    assert out == []
    assert _kv(_ch(s)) == (S.FAULT, R.INVALID_READING) and _ch(s).force is None
    bus.value = 0  # a real zero is QUIET, and carries no invalid flag
    assert "fsr_invalid" not in reader.read_all()
    s.poll()
    assert _kv(_ch(s)) == (S.QUIET, None)


def test_c5_adc_to_unit_behaviour_is_unchanged():
    assert adc_to_unit("junk") == 0.0 and adc_to_unit(float("nan")) == 0.0 and adc_to_unit(None) == 0.0
    assert adc_to_unit(32767) == 1.0 and adc_to_unit(99999) == 1.0 and adc_to_unit(16383.5) == pytest.approx(0.5)


def test_stage_error_is_recorded_not_left_stale(monkeypatch):
    s = _seat(Calm())
    s.poll()
    assert _ch(s).state is S.QUIET

    def boom(*a, **k):
        raise RuntimeError("stage broke")

    monkeypatch.setattr("reflexkernel.perception.hardware_sensor.extract_tier1", boom)
    s.force_raw({"fsr": [0.5, 0, 0, 0]})
    assert s.poll() == []
    assert _kv(_ch(s)) == (S.FAULT, R.STAGE_ERROR)


# ----------------------------------------------------------------------------- g1


def _extract_base(dest: Path) -> None:
    try:
        tar_bytes = subprocess.run(
            ["git", "archive", "--format=tar", BASE_SHA, "--", "EmbodI", "SensoryCortex"],
            cwd=GB_ROOT, check=True, capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        pytest.skip(f"base commit {BASE_SHA[:8]} not available from git: {e}")
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        tf.extractall(dest)


def _run_driver(rk_dir: Path, gb_root: Path, out: Path, saddle: bool) -> Dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if k not in ("G1_RK_ROOT", "PYTHONPATH")}
    env["PYTHONPATH"] = os.pathsep.join([str(rk_dir / "src"), str(gb_root)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if saddle:
        env["G1_RK_ROOT"] = str(rk_dir)
    subprocess.run([sys.executable, str(DRIVER), str(out)], cwd=rk_dir, env=env, check=True,
                   capture_output=True, timeout=300)
    return json.loads(out.read_text(encoding="utf-8"))


HAS_SADDLE = all(importlib.util.find_spec(m) for m in ("fastapi", "httpx"))


@pytest.fixture(scope="module")
def traces(tmp_path_factory):
    work = tmp_path_factory.mktemp("g1")
    base_root = work / "base"
    base_root.mkdir()
    _extract_base(base_root)
    before = _run_driver(base_root / "EmbodI" / "ReflexKernel", base_root, work / "before.json", HAS_SADDLE)
    after = _run_driver(RK, GB_ROOT, work / "after.json", HAS_SADDLE)
    return before, after


def _canon(x: Any) -> str:
    return json.dumps(x, sort_keys=True)


def _physical_only(trace: List[Any]) -> List[Any]:
    """Keep only sensations sourced from a real pad read (source_features fsr.*)."""
    out: List[Any] = []
    for step in trace:
        if isinstance(step, list):
            out.append([
                x for x in step
                if isinstance(x, dict) and any(str(f).startswith("fsr") for f in (x.get("source_features") or []))
            ])
        else:
            out.append(step)
    return out


FELT_KEYS = [("sensor_tau35", "felt"), ("sensor_tau35", "forced_felt"), ("sensor_tau2", "felt"), ("sensor_tau2", "forced_felt")]


@pytest.mark.parametrize("path", FELT_KEYS)
def test_g1_sensor_level_felt_is_identical_before_and_after(traces, path):
    before, after = traces
    a, b = before[path[0]][path[1]], after[path[0]][path[1]]
    assert len(a) >= 6
    assert any(a), "trace must actually feel something, or g1 proves nothing"
    assert _canon(a) == _canon(b)


@pytest.mark.skipif(not HAS_SADDLE, reason="fastapi/httpx not installed")
@pytest.mark.parametrize("key", ["sensations", "kernel_sensations", "feel_line"])
def test_g1_saddle_felt_is_identical_before_and_after(traces, key):
    before, after = traces
    a, b = before["saddle"][key], after["saddle"][key]
    assert len(a) == 15 and any(a)
    if key in ("sensations", "kernel_sensations"):
        # Live-feel honesty (2026-12-27): the base saddle trace padded a felt pad with
        # virtual theater (whole_body filler + ambient_temp "breeze"). A hardware seat
        # now passes only real pad senses, so g1 compares the physical (fsr.*) felt
        # sensations, which must stay identical. See test_live_honest_feel_no_synthetic_ambient.py.
        a, b = _physical_only(a), _physical_only(b)
        assert any(a), "physical felt trace must not be empty"
        assert _canon(a) == _canon(b)
        return
    # feel_line: the base line carried virtual-driven arousal, the whole_body breeze
    # and simulated breath_depth, so the line itself cannot be byte-identical. Assert
    # the live line carries none of that theater; the physical pad sensations behind
    # it stay identical to base (checked below).
    assert not any(
        tok in str(x).lower() for x in b for tok in ("breath_depth", "autonomic", "whole_body=", "breeze")
    )
    assert _physical_only(before["saddle"]["sensations"]) == _physical_only(after["saddle"]["sensations"])


@pytest.mark.parametrize("path", FELT_KEYS[:2])
def test_g1_sensor_level_felt_matches_committed_baseline_capture(path):
    """Same check without git: the felt output captured from the base commit and committed."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    after = _run_driver_cached()
    assert _canon(golden[path[0]][path[1]]) == _canon(after[path[0]][path[1]])


_CACHED: Dict[str, Any] = {}


def _run_driver_cached() -> Dict[str, Any]:
    if "after" not in _CACHED:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _CACHED["after"] = _run_driver(RK, GB_ROOT, Path(d) / "after.json", False)
    return _CACHED["after"]


def test_q8_resting_fixture_felt_is_identical_before_and_after(traces):
    """q8 (Crosstalk 12-11): the signed idle fixture through the feel path, before and after the record change."""
    before, after = traces
    a, b = before["resting_q8"]["felt"], after["resting_q8"]["felt"]
    assert len(a) == before["resting_q8"]["n"] and any(a)
    assert _canon(a) == _canon(b)


def test_g1_the_only_stimulus_change_is_the_fabricated_zero(traces):
    """Intended change, named: polls whose read failed while a glow remained lose their value-0.0 Stimulus."""
    before, after = traces
    for tau in ("sensor_tau35", "sensor_tau2"):
        for i, (x, y) in enumerate(zip(before[tau]["stimuli"], after[tau]["stimuli"])):
            if x == y:
                continue
            assert y == [], (tau, i, "after-fix poll must carry no Stimulus where it differs")
            assert x and all(s["value"] == 0.0 and s["source_path"] == "physical" and s["afterglow"] > 0 for s in x), (tau, i)
        assert any(x != y for x, y in zip(before[tau]["stimuli"], after[tau]["stimuli"])), "trace must exercise the fix"
