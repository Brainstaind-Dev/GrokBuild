"""
Rest tiers in Coherence (sim only). Bob 2026-12-13: the rest band and tiers live downstream, on the
same tick, next to ABSENCE_POLL_THRESHOLD. The record, kernel, sensor and felt path take on no band.

Every edge value below is an EXAMPLE FIXTURE VALUE for the tests. None is Bob's number, and none
is a default anywhere in the source. Fixture only; fake is not flesh.
"""

from __future__ import annotations

import ast
import dataclasses
import re
from pathlib import Path
from typing import List, Optional

import pytest

from reflexkernel.coherence import (
    ABSENCE_POLL_THRESHOLD,
    ChannelCoherence,
    Coherence,
    CoherenceFrame,
    RestTier,
    RestTierEdges,
    fuse,
)
from reflexkernel.abstraction.hardware import FakeAIN0Bus, HardwareSensorReader
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.rest_sitting import describe_sitting
from reflexkernel.types import Residual, ResidualReason as R, ResidualState as S, RestStatus

RK = Path(__file__).resolve().parents[1]
SRC = RK / "src" / "reflexkernel"

EXAMPLE_EDGES = RestTierEdges(rest_max=2.0, faint_max=10.0)  # EXAMPLE FIXTURE VALUES, not Bob's numbers
CFG = 0x42A3


def _rec(departure: Optional[float], status: RestStatus = RestStatus.WITNESSED, *, site: Optional[str] = "torso_front",
         t_read: float = 0.0, state: S = S.PRESENT, reason: Optional[R] = None, polls_missed: int = 0,
         channel: int = 0) -> Residual:
    answered = state in (S.PRESENT, S.QUIET)
    return Residual(
        stage_id="hardware", channel=channel, site=site, state=state, reason=reason,
        force=0.0 if answered else None, afterglow=None, afterglow_basis=None, t_read=t_read,
        polls_missed=polls_missed,
        raw_counts=5 if answered else None, config_word=CFG if answered else None,
        rest_status=status if answered else None,
        rest_departure=departure if (answered and status is RestStatus.WITNESSED) else None,
    )


def _tier(departure: float, edges: RestTierEdges = EXAMPLE_EDGES) -> ChannelCoherence:
    return fuse(1, [_rec(departure)], edges, seq=1).channels[0]


# ----------------------------------------------------------------------------- unknown, never REST


def test_edges_are_unset_by_default_with_no_numbers_anywhere():
    e = RestTierEdges()
    assert (e.rest_max, e.faint_max, e.set) == (None, None, False)
    assert all(f.default is None for f in dataclasses.fields(RestTierEdges))
    assert Coherence().edges == RestTierEdges()


@pytest.mark.parametrize("edges", [RestTierEdges(), RestTierEdges(rest_max=2.0), RestTierEdges(faint_max=10.0)])
@pytest.mark.parametrize("departure", [0.0, 0.5, -0.5, 5.0, 500.0])
def test_witnessed_but_edges_unset_or_partial_is_unknown_never_rest(edges, departure):
    c = fuse(1, [_rec(departure)], edges, seq=1).channels[0]
    assert c.tier is RestTier.UNKNOWN and c.touch_excess is None
    assert c.departure == departure  # the signed departure is still carried


@pytest.mark.parametrize("status", [RestStatus.UNWITNESSED, RestStatus.TEXTURE_MISSING_UNKNOWN, RestStatus.CONFIG_MISMATCH])
def test_no_usable_rest_is_unknown_even_with_example_edges(status):
    c = fuse(1, [_rec(0.0, status)], EXAMPLE_EDGES, seq=1).channels[0]
    assert c.tier is RestTier.UNKNOWN and c.departure is None and c.direction is None


@pytest.mark.parametrize(
    "state,reason,pm",
    [(S.FAULT, R.READ_ERROR, 0), (S.FAULT, R.INVALID_READING, 0), (S.NOT_REACHED, R.NOT_CONNECTED, 1),
     (S.NOT_REACHED, R.NOT_CONNECTED, 7), (S.NOT_THERE, R.NOT_ENUMERATED, 0), (S.NOT_THERE, R.CHANNEL_ABSENT, 0)],
)
def test_records_that_did_not_answer_are_unknown_and_absence_logic_is_undisturbed(state, reason, pm):
    c = fuse(1, [_rec(None, state=state, reason=reason, polls_missed=pm)], EXAMPLE_EDGES, seq=1).channels[0]
    assert c.tier is RestTier.UNKNOWN and c.touch_excess is None
    assert c.absence_noticed == (state is S.NOT_REACHED and pm >= ABSENCE_POLL_THRESHOLD)


def test_edges_refuse_nonsense():
    for bad in (dict(rest_max=-1.0), dict(faint_max=float("nan")), dict(rest_max=float("inf")), dict(rest_max=True),
                dict(rest_max=5.0, faint_max=4.0)):
        with pytest.raises(ValueError):
            RestTierEdges(**bad)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- the tiers


@pytest.mark.parametrize("d", [0.0, 1.0, -1.0, 2.0, -2.0])
def test_inside_the_band_is_rest(d):
    c = _tier(d)
    assert c.tier is RestTier.REST and c.touch_excess is None


@pytest.mark.parametrize("d,sign", [(2.5, 1), (10.0, 1), (-2.5, -1), (-10.0, -1)])
def test_faint_departure_carries_signed_magnitude_direction_site_and_order_and_nothing_else(d, sign):
    frame = fuse(7, [_rec(d, t_read=12.5)], EXAMPLE_EDGES, seq=41)
    c = frame.channels[0]
    assert c.tier is RestTier.FAINT_DEPARTURE
    assert (c.departure, c.direction, c.site) == (d, sign, "torso_front")
    assert (c.tick, c.seq, c.t_read, frame.tick, frame.seq) == (7, 41, 12.5, 7, 41)
    assert c.touch_excess is None  # a faint departure is not a gradient and not a touch


def test_faint_tier_has_no_name_label_or_cause_anywhere():
    names = {f.name for f in dataclasses.fields(ChannelCoherence)} | {f.name for f in dataclasses.fields(CoherenceFrame)}
    assert not any(re.search(r"label|name|kind|cause|source|guess|zone", n) for n in names - {"stage_id"}), names
    assert {t.value for t in RestTier} == {"UNKNOWN", "REST", "FAINT_DEPARTURE", "TOUCH"}
    text = (SRC / "coherence.py").read_text(encoding="utf-8")
    assert not re.findall(r"\b(breeze|wind|air|draft|draught|brush|insect|hand|finger|fan|blow|puff|stroke)\b", text, re.I)
    tree = ast.parse(text)
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not any(re.search(r"breeze|wind|\bair\b", s, re.I) for s in strings)


@pytest.mark.parametrize("d", [10.5, 11.0, 60.0, 25780.0, -10.5, -60.0, -25780.0])
def test_touch_is_a_gradient_beyond_the_faint_edge(d):
    c = _tier(d)
    assert c.tier is RestTier.TOUCH
    assert c.touch_excess == abs(d) - EXAMPLE_EDGES.faint_max
    assert c.direction == (1 if d > 0 else -1)


def test_touch_gradient_is_strictly_monotonic_and_continuous_not_a_switch():
    ds = [10.0 + 0.001, 10.01, 10.5, 11, 13.7, 20, 100, 1000.25, 25780]
    ex = [_tier(d).touch_excess for d in ds]
    assert all(b > a for a, b in zip(ex, ex[1:]))
    assert len(set(ex)) == len(ds) and set(ex) != {0.0, 1.0}
    for d in (10.5, 40.0, 300.0):  # a tiny step in departure is a tiny step in the gradient
        step = 1e-3
        assert abs((_tier(d + step).touch_excess - _tier(d).touch_excess) - step) < 1e-9
    assert _tier(10.0).tier is RestTier.FAINT_DEPARTURE and _tier(10.0 + 1e-9).tier is RestTier.TOUCH


@pytest.mark.parametrize("d", [0.0, 1.5, 2.0, 2.5, 7.0, 10.0, 10.5, 90.0])
def test_negative_departures_are_symmetric(d):
    p, n = _tier(d), _tier(-d)
    assert (p.tier, p.touch_excess) == (n.tier, n.touch_excess)
    if d:
        assert (p.direction, n.direction, n.departure) == (1, -1, -d)
    else:
        assert p.direction is None


# ----------------------------------------------------------------------------- ordering


def test_one_frame_keeps_record_order_site_and_read_time_for_several_sites():
    recs = [_rec(3.0, site="a", t_read=1.0, channel=0), _rec(-4.0, site="b", t_read=1.1, channel=0),
            _rec(0.0, site=None, t_read=1.2, channel=1)]
    f = fuse(9, recs, EXAMPLE_EDGES, seq=3)
    assert [(c.site, c.tick, c.seq) for c in f.channels] == [("a", 9, 3), ("b", 9, 3), (None, 9, 3)]
    assert [c.t_read for c in f.channels] == [1.0, 1.1, 1.2]


@pytest.fixture
def rig():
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
    k.start()
    try:
        yield k, hw, bus
    finally:
        k.stop()


def _sitting():
    reads = [-3, -2, -2, -1, -1, -1, 0, 0, 1, 2] * 20
    return describe_sitting(reads, config_word=CFG, witnessed_by="fixture (sim)")


def _run(k, hw, bus, coh, counts):
    out = []
    for v in counts:
        bus.ain0 = v
        k.step()
        out.append((coh.last_frame, coh.last_frame.channels[0]))
    return out


def test_multi_tick_sequence_is_strictly_ordered_so_travel_can_be_rebuilt(rig):
    k, hw, bus = rig
    hw.set_rest_sitting(_sitting())
    coh = Coherence.attach(k, EXAMPLE_EDGES)
    out = _run(k, hw, bus, coh, [-1, 4, 6, 3, -8, 40, -1])
    frames = [f for f, _ in out]
    assert [f.seq for f in frames] == list(range(1, 8))
    assert all(b.tick > a.tick for a, b in zip(frames, frames[1:]))
    ts = [c.t_read for _, c in out]
    assert all(b >= a for a, b in zip(ts, ts[1:]))
    assert [(c.tick, c.seq) for _, c in out] == [(f.tick, f.seq) for f in frames]
    assert [c.tier for _, c in out] == [RestTier.REST, RestTier.FAINT_DEPARTURE, RestTier.FAINT_DEPARTURE,
                                        RestTier.FAINT_DEPARTURE, RestTier.FAINT_DEPARTURE, RestTier.TOUCH,
                                        RestTier.REST]
    assert [c.direction for _, c in out][1:6] == [1, 1, 1, -1, 1]


def test_end_to_end_default_coherence_is_unknown_even_with_a_sitting(rig):
    k, hw, bus = rig
    hw.set_rest_sitting(_sitting())
    coh = Coherence.attach(k)  # edges unset
    out = _run(k, hw, bus, coh, [-1, 0, 500])
    assert [c.tier for _, c in out] == [RestTier.UNKNOWN] * 3
    assert [c.departure is not None for _, c in out] == [True] * 3


@pytest.mark.parametrize("sitting", [None, "flat"])
def test_end_to_end_no_usable_sitting_is_unknown(rig, sitting):
    k, hw, bus = rig
    if sitting == "flat":
        hw.set_rest_sitting(describe_sitting([0] * 50, config_word=CFG, witnessed_by="fixture (sim)"))
    coh = Coherence.attach(k, EXAMPLE_EDGES)
    out = _run(k, hw, bus, coh, [0, -1, 0])
    assert [c.tier for _, c in out] == [RestTier.UNKNOWN] * 3


def test_end_to_end_other_config_word_is_unknown(rig):
    k, hw, bus = rig
    hw.set_rest_sitting(describe_sitting([-1, 0, 1, 0] * 10, config_word=0xC383, witnessed_by="fixture (sim)"))
    coh = Coherence.attach(k, EXAMPLE_EDGES)
    assert [c.tier for _, c in _run(k, hw, bus, coh, [0, 0])] == [RestTier.UNKNOWN] * 2


def test_absence_from_the_q1_slice_is_unchanged_with_tiers_on(rig):
    k, hw, bus = rig
    hw.set_rest_sitting(_sitting())
    coh = Coherence.attach(k, EXAMPLE_EDGES)
    _run(k, hw, bus, coh, [0])
    hw.bind_backend(type("NC", (), {"connected": False})())
    got = []
    for _ in range(7):
        k.step()
        c = coh.last_frame.channels[0]
        got.append((c.polls_missed, c.absence_noticed, c.tier))
    assert got == [(n, n >= 5, RestTier.UNKNOWN) for n in range(1, 8)]


# ----------------------------------------------------------------------------- the boundary


def _imports(tree: ast.AST) -> List[str]:
    out: List[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            out += [n.module or ""] + [a.name for a in n.names]
    return out


def test_tier_logic_lives_only_in_coherence():
    pat = re.compile(r"rest_?tier|faint|touch_excess|rest_max|faint_max|tier_?edge", re.I)
    for p in SRC.rglob("*.py"):
        if p.name == "coherence.py" and p.parent == SRC:
            continue
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8-sig"))):
            for a in ("id", "attr", "name", "arg"):
                v = getattr(n, a, None)
                if isinstance(v, str):
                    assert not pat.search(v), (p.relative_to(SRC).as_posix(), v)
    for name in ("kernel.py", "perception/hardware_sensor.py", "perception/base.py", "types.py"):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8-sig"))
        assert not any("coherence" in m for m in _imports(tree)), name


def test_record_state_still_ignores_the_band(rig):
    k, hw, bus = rig
    hw.set_rest_sitting(_sitting())
    bus.ain0 = -3
    k.step()
    r = k.last_residuals[0]
    assert r.state is S.QUIET and r.raw_counts == -3  # Residual.state unchanged; no tier on the record
    assert not [f.name for f in dataclasses.fields(Residual) if "tier" in f.name or "band" in f.name]


def test_frame_is_immutable_and_pure():
    a = fuse(3, [_rec(5.0)], EXAMPLE_EDGES, seq=2)
    assert a == fuse(3, [_rec(5.0)], EXAMPLE_EDGES, seq=2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.channels[0].tier = RestTier.REST  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        EXAMPLE_EDGES.rest_max = 99.0  # type: ignore[misc]
