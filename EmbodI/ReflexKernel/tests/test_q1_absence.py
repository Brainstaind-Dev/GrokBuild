"""
Q1 boundary + 5-missed-poll absence (sim only), on top of C1-record.

Bob 2026-12-12: only NOT_CONNECTED is missing. A read error or an invalid reading is not missing.
The kernel carries per-channel Residual records (with polls_missed) and never interprets them.
Coherence, its own module downstream of the kernel, runs in the same process on the same tick and
notices absence at ABSENCE_POLL_THRESHOLD (5) consecutive NOT_CONNECTED polls.

Fixture backends only. Fake is not flesh.
"""

from __future__ import annotations

import ast
import threading
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, Dict, List

import pytest

from reflexkernel.coherence import ABSENCE_POLL_THRESHOLD, Coherence, fuse
from reflexkernel.kernel import ReflexKernel
from reflexkernel.types import Residual, ResidualReason as R, ResidualState as S

RK = Path(__file__).resolve().parents[1]
SRC = RK / "src" / "reflexkernel"


class Line:
    """Backend whose next poll the test picks: nc / raise / invalid / ok:<v>."""

    def __init__(self) -> None:
        self.mode = "ok:0"

    @property
    def connected(self) -> bool:
        return self.mode != "nc"

    def read_all(self) -> Dict[str, Any]:
        if self.mode == "raise":
            raise IOError("bus down")
        if self.mode == "invalid":
            return {"fsr": [float("nan"), 0.0, 0.0, 0.0]}
        return {"fsr": [float(self.mode.split(":")[1]), 0.0, 0.0, 0.0]}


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
    hw = k.perception.get("hardware")
    line = Line()
    hw.bind_backend(line)
    coh = Coherence.attach(k)
    k.start()
    try:
        yield k, hw, line, coh
    finally:
        k.stop()


def _tick(rig, mode: str):
    k, hw, line, coh = rig
    line.mode = mode
    k.step()
    rec = next(r for r in k.last_residuals if r.stage_id == "hardware" and r.channel == 0)
    frame = coh.last_frame
    assert frame is not None and frame.tick == k.state.tick  # same tick
    ch0 = next(c for c in frame.channels if c.channel == 0)
    return rec, ch0


def _run(rig, modes: List[str]):
    return [_tick(rig, m) for m in modes]


# ----------------------------------------------------------------------------- classification


def test_only_not_connected_is_missing(rig):
    k, hw, line, coh = rig
    got = {m: _tick(rig, m)[0] for m in ("nc", "raise", "invalid", "ok:0", "ok:0.4")}
    assert (got["nc"].state, got["nc"].reason, got["nc"].polls_missed) == (S.NOT_REACHED, R.NOT_CONNECTED, 1)
    assert (got["raise"].state, got["raise"].reason, got["raise"].polls_missed) == (S.FAULT, R.READ_ERROR, 0)
    assert (got["invalid"].state, got["invalid"].reason, got["invalid"].polls_missed) == (S.FAULT, R.INVALID_READING, 0)
    assert (got["ok:0"].state, got["ok:0"].polls_missed) == (S.QUIET, 0)
    assert (got["ok:0.4"].state, got["ok:0.4"].polls_missed) == (S.PRESENT, 0)
    for r in got.values():
        if r.state not in (S.PRESENT, S.QUIET):
            assert r.force is None


def test_residual_polls_missed_invariant():
    kw = dict(stage_id="hardware", channel=0, site="torso_front", force=None, afterglow=None, afterglow_basis=None, t_read=0.0)
    Residual(state=S.NOT_REACHED, reason=R.NOT_CONNECTED, polls_missed=1, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.NOT_REACHED, reason=R.NOT_CONNECTED, polls_missed=0, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.FAULT, reason=R.READ_ERROR, polls_missed=1, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.NOT_REACHED, reason=R.READ_ERROR, polls_missed=1, **kw)  # a read error is not missing
    with pytest.raises(ValueError):
        Residual(state=S.FAULT, reason=R.NOT_CONNECTED, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.NOT_THERE, reason=R.CHANNEL_ABSENT, polls_missed=2, **kw)


def test_fault_keeps_afterglow_with_fault_basis(rig):
    _tick(rig, "ok:0.6")
    rec, _ = _tick(rig, "raise")
    assert rec.state is S.FAULT and rec.afterglow is not None and rec.afterglow_basis is S.FAULT
    rec, _ = _tick(rig, "nc")
    assert rec.state is S.NOT_REACHED and rec.afterglow is not None and rec.afterglow_basis is S.NOT_REACHED


# ----------------------------------------------------------------------------- the 5-poll boundary


def test_threshold_is_bobs_five():
    assert ABSENCE_POLL_THRESHOLD == 5


def test_polls_1_to_4_counted_not_absent_then_5_plus_absent_same_tick(rig):
    out = _run(rig, ["nc"] * 7)
    assert [r.polls_missed for r, _ in out] == [1, 2, 3, 4, 5, 6, 7]
    assert all((r.state, r.reason) == (S.NOT_REACHED, R.NOT_CONNECTED) for r, _ in out)
    assert [c.absence_noticed for _, c in out] == [False] * 4 + [True] * 3
    assert [c.polls_missed for _, c in out] == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.parametrize("mode,reason", [("raise", R.READ_ERROR), ("invalid", R.INVALID_READING)])
def test_ten_faults_never_count_and_never_absent(rig, mode, reason):
    out = _run(rig, [mode] * 10)
    assert all((r.state, r.reason, r.polls_missed) == (S.FAULT, reason, 0) for r, _ in out)
    assert not any(c.absence_noticed for _, c in out)


@pytest.mark.parametrize("breaker", ["raise", "invalid", "ok:0", "ok:0.3"])
def test_interleaved_streak_resets_and_never_reaches_five(rig, breaker):
    out = _run(rig, ["nc"] * 4 + [breaker] + ["nc"] * 4)
    assert [r.polls_missed for r, _ in out] == [1, 2, 3, 4, 0, 1, 2, 3, 4]
    assert not any(c.absence_noticed for _, c in out)


def test_not_there_resets_the_streak(rig):
    k, hw, line, coh = rig
    _run(rig, ["nc"] * 4)
    hw.bind_backend(None)
    k.step()
    rec = k.last_residuals[0]
    assert (rec.state, rec.reason, rec.polls_missed) == (S.NOT_THERE, R.NOT_ENUMERATED, 0)
    hw.bind_backend(line)
    out = _run(rig, ["nc"] * 4)
    assert [r.polls_missed for r, _ in out] == [1, 2, 3, 4]
    assert not any(c.absence_noticed for _, c in out)


def test_recovery_clears_absence_on_the_same_tick(rig):
    out = _run(rig, ["nc"] * 5)
    assert out[-1][1].absence_noticed and out[-1][0].polls_missed == 5
    rec, ch = _tick(rig, "ok:0")
    assert (rec.state, rec.polls_missed) == (S.QUIET, 0)
    assert ch.absence_noticed is False


def test_channels_1_to_3_are_not_there_never_missing(rig):
    _run(rig, ["nc"] * 6)
    k, _, _, coh = rig
    others = [r for r in k.last_residuals if r.channel != 0]
    assert [(r.state, r.reason, r.polls_missed) for r in others] == [(S.NOT_THERE, R.CHANNEL_ABSENT, 0)] * 3
    assert [c.channel for c in coh.last_frame.absent] == [0]


# ----------------------------------------------------------------------------- the carry lane


def test_kernel_carries_the_sensor_records_unchanged(rig):
    k, hw, _, _ = rig
    _tick(rig, "nc")
    assert len(k.last_residuals) == 4
    assert all(a is b for a, b in zip(k.last_residuals, hw.last_records))  # carried, not rebuilt


def test_no_poll_this_tick_means_no_records_not_stale_ones(rig):
    k, hw, _, coh = rig
    _tick(rig, "nc")
    hw.stop()  # collect() skips a stopped sensor: nothing was read this tick
    k.step()
    assert k.last_residuals == ()
    assert coh.last_frame.tick == k.state.tick and coh.last_frame.channels == ()


def test_step_return_value_is_unchanged(rig):
    k, _, line, _ = rig
    line.mode = "nc"
    out = k.step()
    assert isinstance(out, list)  # List[ReflexAction], as before


def test_a_failing_listener_does_not_break_the_tick(rig):
    k, _, line, coh = rig

    def bad(tick, residuals):
        raise RuntimeError("downstream broke")

    k.add_tick_listener(bad)
    line.mode = "nc"
    k.step()
    assert k.last_residuals and coh.last_frame.tick == k.state.tick


# ----------------------------------------------------------------------------- the Q1 boundary


def test_coherence_runs_synchronously_in_the_same_thread_on_the_same_tick(rig):
    k, _, line, coh = rig
    seen: List[tuple] = []
    returned = {"done": False}

    def spy(tick, residuals):
        seen.append((threading.get_ident(), tick, k.state.tick, returned["done"], len(residuals)))

    k.add_tick_listener(spy)
    threads_before = threading.active_count()
    line.mode = "nc"
    k.step()
    returned["done"] = True
    assert seen == [(threading.get_ident(), k.state.tick, k.state.tick, False, 4)]
    assert threading.active_count() == threads_before  # no thread was added for the hand-off


def _ast(name: str) -> ast.AST:
    return ast.parse((SRC / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("module", ["kernel.py", "perception/hardware_sensor.py", "perception/base.py", "types.py"])
def test_below_the_cord_has_no_absence_interpretation(module):
    tree = _ast(module)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            assert not any("coherence" in n for n in names), (module, names)
        if isinstance(node, ast.Name):
            assert "absence" not in node.id.lower(), (module, node.id)
        if isinstance(node, ast.Attribute):
            assert "absence" not in node.attr.lower(), (module, node.attr)
        if isinstance(node, ast.Compare):
            src = ast.unparse(node)
            assert "polls_missed" not in src or module == "types.py", (module, src)


def test_the_threshold_lives_only_in_coherence():
    hits = [p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py") if "ABSENCE_POLL_THRESHOLD" in p.read_text(encoding="utf-8")]
    assert hits == ["coherence.py"]


def test_coherence_frame_is_immutable_and_pure():
    r = Residual(stage_id="hardware", channel=0, site="torso_front", state=S.NOT_REACHED, reason=R.NOT_CONNECTED,
                 force=None, afterglow=None, afterglow_basis=None, t_read=0.0, polls_missed=5)
    a, b = fuse(3, [r]), fuse(3, [r])
    assert a == b and a.absent[0].absence_noticed
    with pytest.raises(FrozenInstanceError):
        a.channels[0].absence_noticed = False  # type: ignore[misc]


def test_coherence_never_touches_the_felt_path(rig):
    k, _, line, _ = rig
    _run(rig, ["ok:0.5"])
    felt_before = [(s.zone, s.description) for s in k.get_last_sensations()]
    tree = _ast("coherence.py")
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"set_last_sensations", "_last_sensations", "bind_feel_cache"}
    assert felt_before  # the seat fed the feel-cache on this tick; Coherence only read records
