"""Stage 1 (Voice) H-o hop tee + join header, H-p voicing_periodicity, side-by-side join.

Offline only: synthetic PCM through FakeI2SPCMBus and the virtual sim stepper.
No hardware, no sounddevice, no AfferentBus.
"""
from __future__ import annotations

import math
import threading
import time

from collections import deque

import numpy as np
import pytest

import reflexkernel.perception.auditory_bank_core as core
import reflexkernel.perception.auditory_hop_tee as tee_mod
import reflexkernel.perception.ics43434_adapter as ics
import reflexkernel.perception.virtual_auditory_bank as vab
from reflexkernel.perception.auditory_hop_tee import (
    FRAMING_SIDE_BY_SIDE,
    REASON_INVALID_HOP,
    REASON_TEE_OVERRUN,
    HopRecord,
    HopTee,
    SpeechSpan,
    VirtualAuditorySimStepper,
    join_above_cord,
    segment_stream_b,
)
from reflexkernel.types import ResidualReason

HOP = 800
SR = 16000


# ---------------------------------------------------------------- helpers


def tone(freq: float, n: int, sr: int = SR, amp: float = 0.3) -> np.ndarray:
    t = np.arange(n) / sr
    return amp * np.sin(2 * np.pi * freq * t)


def harmonics(f0: float, n: int, k_max: int = 8, sr: int = SR) -> np.ndarray:
    t = np.arange(n) / sr
    return sum((0.25 / k) * np.sin(2 * np.pi * f0 * k * t) for k in range(1, k_max + 1))


def dither_stereo(n: int, seed: int = 5) -> np.ndarray:
    rng = np.random.default_rng(seed)
    vals = rng.integers(-3, 4, (n, 2)).astype(np.int32)
    vals[vals == 0] = 1
    return np.left_shift(vals, 8)


def hw_frames(x: np.ndarray, seed: int = 5) -> np.ndarray:
    # connect() consumes one probe block, so prepend one hop of dither.
    x = np.concatenate([dither_stereo(HOP, seed + 1)[:, 0].astype(np.float64) / float(2 ** 23), x])
    left = ics.pack_s32_24in32(x)
    right = dither_stereo(len(x), seed)[:, 1]
    return np.stack([left, right], axis=1)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        self.t += 0.05
        return self.t


def hw_adapter(frames, *, script=None, rate=SR, tee=None):
    bus = ics.FakeI2SPCMBus(frames, script=script)
    ad = ics.ICS43434CaptureAdapter(bus, channel="left", bus_sample_rate=rate, hop_tee=tee)
    return ad, bus


# ---------------------------------------------------------------- H-o hardware


def test_hardware_tee_carries_join_header_and_same_hop():
    x = tone(150.0, HOP * 6)
    clock = Clock()
    tee = HopTee(provenance="hardware", source_path="hw:ics43434_left", session_id="s1", clock=clock)
    ad, bus = hw_adapter(hw_frames(x), tee=tee)
    assert ad.connect() is True
    sub = ad.hop_tee.subscribe("stream_b")
    steps = [ad.step() for _ in range(6)]
    recs = sub.drain()
    assert len(recs) == 6
    assert [r.hop_index for r in recs] == list(range(6))
    ts = [r.header.t_read for r in recs]
    assert all(b > a for a, b in zip(ts, ts[1:]))
    for r, s in zip(recs, steps):
        assert s.ok
        assert r.ok and r.reason is None and r.hop is not None
        assert r.header.as_tuple()[:4] == ("hardware", "hw:ics43434_left", "s1", r.hop_index)
        assert len(r.hop) == HOP and r.hop.dtype == np.float64
        assert not r.hop.flags.writeable  # Stream B cannot alter the captured hop
    # Stream A log mirrors the teed steps with the same headers.
    assert [a.header for a in tee.stream_a] == [r.header for r in recs]
    assert all(a.ok and a.pattern is not None for a in tee.stream_a)
    # One capture owner: the bus was opened once (connect) and read only by the adapter.
    assert bus.open_calls == 1


def test_hardware_tee_default_created_and_session_ids_distinct():
    ad1, _ = hw_adapter(hw_frames(tone(150.0, HOP * 2)))
    ad2, _ = hw_adapter(hw_frames(tone(150.0, HOP * 2)))
    assert isinstance(ad1.hop_tee, HopTee)
    assert ad1.hop_tee.session_id != ad2.hop_tee.session_id
    assert ad1.hop_tee.provenance == "hardware"
    assert ad1.hop_tee.source_path == "hw:ics43434_left"


def test_hardware_tee_rejects_mismatched_tee():
    bad = HopTee(provenance="virtual", source_path="virtual")
    with pytest.raises(ValueError):
        ics.ICS43434CaptureAdapter(ics.FakeI2SPCMBus(), hop_tee=bad)


@pytest.mark.parametrize(
    "script, reason",
    [
        (["short"], ResidualReason.INVALID_READING),
        (["shape"], ResidualReason.INVALID_READING),
        (["overrun", "overrun"], ResidualReason.READ_ERROR),
        ([OSError("usb gone"), OSError("usb gone")], ResidualReason.READ_ERROR),
    ],
)
def test_hardware_faults_become_gap_markers_and_bank_does_not_advance(script, reason):
    x = tone(150.0, HOP * 8)
    ad, bus = hw_adapter(hw_frames(x))
    assert ad.connect() is True
    sub = ad.hop_tee.subscribe()
    assert ad.step().ok
    assert ad.step().ok
    tick_before = ad.bank_tick
    bus.push_script(*script)
    s = ad.step()
    assert not s.ok and s.reason is reason
    assert ad.bank_tick == tick_before  # faulted hop never advances the bank
    recs = sub.drain()
    assert [r.ok for r in recs[:2]] == [True, True]
    gap = recs[2]
    assert gap.ok is False and gap.hop is None
    assert gap.reason == reason.value
    assert gap.hop_index == 2
    assert [r.hop_index for r in recs] == list(range(len(recs)))


def test_hardware_dead_bus_gap_then_recovery_indices_stay_monotonic():
    x = tone(150.0, HOP * 10)
    frames = hw_frames(x)
    ad, bus = hw_adapter(frames)
    assert ad.connect() is True
    sub = ad.hop_tee.subscribe()
    ad.step()
    bus._frames = np.zeros((HOP * 6, 2), dtype=np.int32)  # dead bus from here on
    bus._pos = 0
    dead = ad.step()
    assert not dead.ok and dead.reason is ResidualReason.INVALID_READING
    ad.close()
    nc = ad.step()
    assert not nc.ok and nc.reason is ResidualReason.NOT_CONNECTED
    recs = sub.drain()
    assert [r.hop_index for r in recs] == [0, 1, 2]
    assert [r.ok for r in recs] == [True, False, False]
    assert recs[1].reason == "INVALID_READING" and "dead bus" in (recs[1].error or "")
    assert recs[2].reason == "NOT_CONNECTED"


def test_stream_b_never_stitches_across_dead_bus_gap():
    x = tone(150.0, HOP * 10)
    ad, bus = hw_adapter(hw_frames(x))
    assert ad.connect() is True
    sub = ad.hop_tee.subscribe()
    for _ in range(3):
        assert ad.step().ok
    bus.push_script("short")
    assert not ad.step().ok
    for _ in range(2):
        assert ad.step().ok
    spans = segment_stream_b(sub.drain())
    assert [s.status for s in spans] == ["no_words", "gap_interrupted", "no_words"]
    assert (spans[0].hop_start, spans[0].hop_end) == (0, 2)
    assert (spans[1].hop_start, spans[1].hop_end) == (3, 3)
    assert (spans[2].hop_start, spans[2].hop_end) == (4, 5)
    assert all(s.provenance == "hardware" and s.session_id == ad.hop_tee.session_id for s in spans)


# ---------------------------------------------------------------- H-o isolation


def _patterns_without_tee(frames, n):
    ad, _ = hw_adapter(frames)
    assert ad.connect() is True
    out = []
    for _ in range(n):
        s = ad.step()
        out.append((s.ok, None if s.pattern is None else {k: v for k, v in s.pattern.items()}))
    return out


def test_slow_full_stream_b_does_not_block_or_alter_stream_a():
    frames = hw_frames(tone(150.0, HOP * 12))
    base = _patterns_without_tee(frames, 12)
    ad, _ = hw_adapter(frames)
    assert ad.connect() is True
    slow = ad.hop_tee.subscribe("slow", max_queue=3)  # never drained during capture
    fast = ad.hop_tee.subscribe("fast", max_queue=100)
    got = []
    t0 = time.perf_counter()
    for _ in range(12):
        s = ad.step()
        got.append((s.ok, None if s.pattern is None else dict(s.pattern)))
    elapsed = time.perf_counter() - t0
    assert got == base  # Stream A identical with a full Stream B queue
    assert elapsed < 5.0
    fast_recs = fast.drain()
    assert [r.hop_index for r in fast_recs] == list(range(12)) and all(r.ok for r in fast_recs)
    slow_recs = slow.drain()
    assert [r.hop_index for r in slow_recs[:3]] == [0, 1, 2]
    marker = slow_recs[3]
    assert len(slow_recs) == 4
    assert marker.ok is False and marker.reason == REASON_TEE_OVERRUN
    assert (marker.gap_hop_start, marker.gap_hop_end) == (3, 11)
    assert slow.overruns == 9
    spans = segment_stream_b(slow_recs)
    assert [s.status for s in spans] == ["no_words", "gap_interrupted"]
    assert (spans[1].hop_start, spans[1].hop_end) == (3, 11)


def test_overrun_marker_sits_between_kept_records_after_partial_drain():
    tee = HopTee(provenance="virtual", source_path="virtual", clock=Clock())
    sub = tee.subscribe(max_queue=2)
    hop = tone(150.0, HOP)
    tee.publish_hop(hop, None)
    tee.publish_hop(hop, None)
    tee.publish_hop(hop, None)  # lost: index 2
    first = sub.drain()
    assert [r.hop_index for r in first] == [0, 1, 2] and first[2].reason == REASON_TEE_OVERRUN
    tee.publish_hop(hop, None)  # 3
    tee.publish_hop(hop, None)  # 4
    tee.publish_hop(hop, None)  # 5 lost
    tee.publish_hop(hop, None)  # 6 lost
    # free space appears only via drain; nothing new fits, so 5,6 lost
    recs = sub.drain()
    assert [r.hop_index for r in recs] == [3, 4, 5]
    assert recs[2].reason == REASON_TEE_OVERRUN and (recs[2].gap_hop_start, recs[2].gap_hop_end) == (5, 6)


def test_absent_or_throwing_subscriber_never_affects_stream_a():
    frames = hw_frames(tone(150.0, HOP * 5))
    base = _patterns_without_tee(frames, 5)
    ad, _ = hw_adapter(frames)
    assert ad.connect() is True
    # absent: no subscriber at all
    got = []
    for _ in range(2):
        s = ad.step()
        got.append((s.ok, dict(s.pattern)))
    # throwing: corrupt a subscriber so its internal offer raises
    bad = ad.hop_tee.subscribe("bad")
    bad._sub.queue = None  # type: ignore[assignment]
    for _ in range(3):
        s = ad.step()
        got.append((s.ok, dict(s.pattern)))
    assert got == base
    assert ad.hop_tee.publish_errors == 3
    assert ad.hop_tee.next_hop_index == 5


def test_tee_records_are_copies_stream_b_cannot_erase_stream_a():
    ad, _ = hw_adapter(hw_frames(tone(150.0, HOP * 3)))
    assert ad.connect() is True
    sub = ad.hop_tee.subscribe()
    s = ad.step()
    rec = sub.drain()[0]
    with pytest.raises(ValueError):
        rec.hop[0] = 99.0
    a = ad.hop_tee.stream_a[0]
    a.pattern["bands"][0] = 0.123456
    assert s.pattern["bands"][0] != 0.123456


# ---------------------------------------------------------------- H-o virtual sim


def test_virtual_sim_tee_at_matching_hop_boundary():
    clock = Clock()
    sim = VirtualAuditorySimStepper(session_id="v1", clock=clock)
    sub = sim.tee.subscribe()
    x = harmonics(120.0, HOP * 4)
    bank = vab.build_bank()
    for i in range(4):
        hop = x[i * HOP:(i + 1) * HOP]
        p, rec = sim.step(hop)
        ref = vab.tick_bank(bank, hop)
        assert p == ref  # Stream A identical to plain virtual bank
        assert rec.ok and rec.header.as_tuple()[:4] == ("virtual", "virtual", "v1", i)
    recs = sub.drain()
    assert [r.hop_index for r in recs] == [0, 1, 2, 3]
    assert all(r.header.provenance == "virtual" for r in recs)
    assert sim.bank["provenance"] == "virtual"


def test_virtual_sim_bad_hop_is_gap_and_bank_does_not_advance():
    sim = VirtualAuditorySimStepper()
    sub = sim.tee.subscribe()
    sim.step(tone(150.0, HOP))
    tick = sim.bank["_state"]["tick"]
    p, rec = sim.step(tone(150.0, HOP - 1))
    assert p is None and rec.ok is False and rec.reason == REASON_INVALID_HOP
    bad = tone(150.0, HOP).copy()
    bad[3] = np.nan
    p, rec = sim.step(bad)
    assert p is None and rec.reason == REASON_INVALID_HOP
    assert sim.bank["_state"]["tick"] == tick
    sim.step(tone(150.0, HOP))
    recs = sub.drain()
    assert [r.ok for r in recs] == [True, False, False, True]
    assert [r.hop_index for r in recs] == [0, 1, 2, 3]
    spans = segment_stream_b(recs)
    assert [s.status for s in spans] == ["no_words", "gap_interrupted", "gap_interrupted", "no_words"]
    assert (spans[1].hop_start, spans[1].hop_end) == (1, 1)
    assert (spans[2].hop_start, spans[2].hop_end) == (2, 2)


def test_virtual_sim_stepper_stays_virtual_only():
    with pytest.raises(ValueError):
        VirtualAuditorySimStepper(source_path="hw:ics43434_left")
    hw = HopTee(provenance="hardware", source_path="hw:ics43434_left")
    with pytest.raises(ValueError):
        VirtualAuditorySimStepper(tee=hw)


# ---------------------------------------------------------------- side-by-side join


def test_side_by_side_join_attaches_words_to_true_span_without_rewriting_stream_a():
    clock = Clock()
    sim = VirtualAuditorySimStepper(session_id="j1", clock=clock)
    sub = sim.tee.subscribe()
    x = harmonics(140.0, HOP * 8)
    live = []
    for i in range(8):
        p, _ = sim.step(x[i * HOP:(i + 1) * HOP])
        live.append(dict(p))  # Stream A arrives live every 50 ms
    spans = segment_stream_b(sub.drain())
    assert len(spans) == 1
    run = spans[0]
    late_words = SpeechSpan(
        provenance=run.provenance, source_path=run.source_path, session_id=run.session_id,
        hop_start=2, hop_end=5, t_start=run.t_start + 2 * 0.05, t_end=run.t_start + 6 * 0.05,
        status="words", text="hello",
    )
    before = [dict(a.pattern) for a in sim.tee.stream_a]
    joined = join_above_cord(late_words, sim.tee.stream_a)
    assert joined.framing == FRAMING_SIDE_BY_SIDE
    assert joined.span is late_words
    assert [a.header.hop_index for a in joined.stream_a] == [2, 3, 4, 5]
    assert joined.missing_hops == ()
    assert joined.stream_a[0].header.t_read == pytest.approx(late_words.t_start)
    assert [dict(a.pattern) for a in sim.tee.stream_a] == before
    assert [dict(a.pattern) for a in sim.tee.stream_a] == live
    # mutating the joined copy does not reach Stream A
    joined.stream_a[0].pattern["envelope"] = -1.0
    assert sim.tee.stream_a[2].pattern["envelope"] != -1.0


def test_join_ignores_other_sessions_and_reports_missing_hops():
    a = VirtualAuditorySimStepper(session_id="A")
    b = VirtualAuditorySimStepper(session_id="B")
    for _ in range(3):
        a.step(tone(150.0, HOP))
        b.step(tone(150.0, HOP))
    span = SpeechSpan("virtual", "virtual", "A", 1, 4, 0.0, 0.2, "no_words")
    j = join_above_cord(span, list(a.tee.stream_a) + list(b.tee.stream_a))
    assert [r.header.hop_index for r in j.stream_a] == [1, 2]
    assert all(r.header.session_id == "A" for r in j.stream_a)
    assert j.missing_hops == (3, 4)


def test_speech_span_status_contract():
    with pytest.raises(ValueError):
        SpeechSpan("virtual", "virtual", "s", 0, 1, 0.0, 0.1, "words")
    with pytest.raises(ValueError):
        SpeechSpan("virtual", "virtual", "s", 0, 1, 0.0, 0.1, "no_words", text="x")
    with pytest.raises(ValueError):
        SpeechSpan("virtual", "virtual", "s", 0, 1, 0.0, 0.1, "maybe")
    with pytest.raises(ValueError):
        SpeechSpan("virtual", "virtual", "s", 2, 1, 0.0, 0.1, "no_words")


def test_segment_closes_run_on_index_discontinuity():
    tee = HopTee(provenance="virtual", source_path="virtual", clock=Clock())
    hop = tone(150.0, HOP)
    r0 = tee.publish_hop(hop, None)
    r1 = tee.publish_hop(hop, None)
    tee.publish_hop(hop, None)
    r3 = tee.publish_hop(hop, None)
    spans = segment_stream_b([r0, r1, r3])  # index 2 never seen
    assert [(s.hop_start, s.hop_end) for s in spans] == [(0, 1), (3, 3)]


# ---------------------------------------------------------------- H-p voicing


def _voicing_series(x):
    bank = core.build_bank()
    return [core.tick_bank(bank, x[i * HOP:(i + 1) * HOP])["contour"]["voicing_periodicity"]
            for i in range(len(x) // HOP)]


@pytest.mark.parametrize("f0", [90.0, 120.0, 200.0, 250.0, 380.0])
def test_voicing_high_for_periodic_vocal_range(f0):
    vals = _voicing_series(harmonics(f0, HOP * 4))
    assert all(0.0 <= v <= 1.0 for v in vals)
    assert min(vals) > 0.9
    sine = _voicing_series(tone(f0, HOP * 4))
    assert min(sine) > 0.95


def test_voicing_low_for_white_noise_and_separates_from_voiced():
    rng = np.random.default_rng(11)
    noise = _voicing_series(0.3 * rng.standard_normal(HOP * 10))
    voiced = _voicing_series(harmonics(150.0, HOP * 10))
    assert all(0.0 <= v <= 1.0 for v in noise)
    assert float(np.mean(noise)) < 0.35
    assert min(voiced) > max(noise)


def test_voicing_silence_dc_clean_zero():
    assert core.voicing_periodicity(np.zeros(HOP)) == 0.0
    assert core.voicing_periodicity(np.full(HOP, 0.4)) == 0.0
    assert core.voicing_periodicity(np.full(HOP, -0.4)) == 0.0
    tiny = np.full(HOP, 1e-300)
    v = core.voicing_periodicity(tiny)
    assert v == 0.0 and math.isfinite(v)
    assert core.build_bank()["contour"]["voicing_periodicity"] == 0.0
    for v in _voicing_series(np.zeros(HOP * 3)):
        assert v == 0.0


def test_voicing_nonfinite_or_short_is_zero_not_nan():
    x = tone(150.0, HOP)
    x[10] = np.nan
    assert core.voicing_periodicity(x) == 0.0
    assert core.voicing_periodicity(tone(150.0, 100)) == 0.0


def test_voicing_in_hardware_pattern_too():
    ad, _ = hw_adapter(hw_frames(harmonics(150.0, HOP * 4)))
    assert ad.connect() is True
    vals = []
    for _ in range(4):
        s = ad.step()
        assert s.ok
        vals.append(s.pattern["contour"]["voicing_periodicity"])
    assert min(vals) > 0.9


def test_forbidden_floor_theta_and_virtual_isolation_unchanged():
    assert core._FORBIDDEN == ("feel_line", "gloss", "lyrics", "transcript", "route", "label")
    assert vab._FORBIDDEN == core._FORBIDDEN
    # H-l pinned by Bob 2026-12-28 (was placeholder -70.0 / 0.5).
    assert core.FLOOR_DB == -65.0
    assert core.THETA_ON == 0.28
    bank = vab.build_bank()
    p = vab.tick_bank(bank, harmonics(150.0, HOP))
    assert set(p["contour"]) == {"syllabic_mod_3_6hz", "roughness_10_40hz", "voicing_periodicity"}
    for k in core._FORBIDDEN:
        assert k not in p and k not in p["contour"]
    vab.assert_activation_pattern_contract(p)
    with pytest.raises(ValueError):
        vab.build_bank(provenance="hardware", source_path="hw:ics43434_left")
    assert all(s.source == "virtual_auditory_bank" for s in vab.band_stimuli_from_pattern(p))
    src = open(tee_mod.__file__, encoding="utf-8").read()
    assert "import" in src and "afferent_bus" not in src and "AfferentBus(" not in src


# ---------------------------------------------------------------- review follow-up: O(1) overrun state


def _subscriber_retains_nothing_lost(sub_handle):
    sub = sub_handle._sub
    assert not hasattr(sub, "lost")
    for name, val in vars(sub).items():
        if name == "queue":
            continue
        if isinstance(val, (list, deque)):
            assert not any(isinstance(v, HopRecord) for v in val), name
        assert not isinstance(val, np.ndarray), name
        assert not isinstance(val, HopRecord), name


def test_thousands_of_overruns_keep_subscriber_state_constant_and_marker_exact():
    tee = HopTee(provenance="virtual", source_path="virtual", session_id="o1", clock=Clock())
    slow = tee.subscribe("slow", max_queue=4)
    hop = tone(150.0, HOP)
    n = 3004
    for _ in range(n):
        tee.publish_hop(hop, None)
    sub = slow._sub
    assert len(sub.queue) == 4
    assert sub.lost_first_header is not None and sub.lost_first_header.hop_index == 4
    assert sub.lost_last_hop_index == n - 1
    assert sub.overruns == n - 4
    _subscriber_retains_nothing_lost(slow)

    recs = slow.drain()
    assert [r.hop_index for r in recs[:4]] == [0, 1, 2, 3]
    assert len(recs) == 5
    m = recs[4]
    assert m.ok is False and m.reason == REASON_TEE_OVERRUN and m.hop is None
    assert m.header == sub.lost_first_header or m.header.hop_index == 4
    assert (m.gap_hop_start, m.gap_hop_end) == (4, n - 1)
    assert m.error == f"{n - 4} teed record(s) not delivered: subscriber queue full"
    # clean reset
    assert sub.lost_first_header is None and sub.lost_last_hop_index is None
    assert slow.drain() == []

    # subsequent overrun after reset starts a fresh range
    for _ in range(10):
        tee.publish_hop(hop, None)
    recs = slow.drain()
    assert [r.hop_index for r in recs[:4]] == [n, n + 1, n + 2, n + 3]
    assert len(recs) == 5 and recs[4].reason == REASON_TEE_OVERRUN
    assert (recs[4].gap_hop_start, recs[4].gap_hop_end) == (n + 4, n + 9)
    assert recs[4].header.hop_index == n + 4
    assert sub.lost_first_header is None and sub.lost_last_hop_index is None

    spans = segment_stream_b(recs)
    assert [s.status for s in spans] == ["no_words", "gap_interrupted"]


def test_overrun_state_is_constant_with_gap_records_too():
    tee = HopTee(provenance="hardware", source_path="hw:ics43434_left", clock=Clock())
    slow = tee.subscribe("slow", max_queue=2)
    hop = tone(150.0, HOP)
    for i in range(2500):
        if i % 7 == 0:
            tee.publish_gap("INVALID_READING", "dead bus")
        else:
            tee.publish_hop(hop, None)
    _subscriber_retains_nothing_lost(slow)
    recs = slow.drain()
    assert len(recs) == 3
    assert (recs[2].gap_hop_start, recs[2].gap_hop_end) == (2, 2499)


# ---------------------------------------------------------------- review follow-up: thread safety


def test_snapshot_and_join_concurrent_with_publishing_never_raise():
    tee = HopTee(provenance="virtual", source_path="virtual", session_id="c1")
    hop = tone(150.0, HOP)
    pattern = core.build_bank()
    stop = threading.Event()
    errors = []
    published = [0]

    def writer():
        try:
            while not stop.is_set():
                if published[0] % 50 == 49:
                    tee.publish_gap("READ_ERROR", "x")
                else:
                    tee.publish_hop(hop, pattern)
                published[0] += 1
        except Exception as e:  # pragma: no cover
            errors.append(e)

    span = SpeechSpan("virtual", "virtual", "c1", 0, 200, 0.0, 1.0, "no_words")

    def reader():
        try:
            reads = 0
            while not stop.is_set() or reads < 50:
                snap = tee.snapshot_stream_a()
                idx = [a.header.hop_index for a in snap]
                assert idx == sorted(idx)
                join_above_cord(span, tee)
                join_above_cord(span, snap)
                # direct iteration of the live deque would be the unsafe path; snapshot is safe
                reads += 1
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    time.sleep(2.0)
    stop.set()
    for t in threads:
        t.join(10)
    assert errors == []
    assert published[0] > 100
    snap = tee.snapshot_stream_a()
    assert len(snap) == min(published[0], tee_mod.STREAM_A_LOG_HOPS)
    assert tee.publish_errors == 0


def test_join_accepts_hop_tee_and_iterable_identically():
    sim = VirtualAuditorySimStepper(session_id="jt")
    x = harmonics(150.0, HOP * 6)
    for i in range(6):
        sim.step(x[i * HOP:(i + 1) * HOP])
    span = SpeechSpan("virtual", "virtual", "jt", 1, 3, 0.0, 0.2, "no_words")
    a = join_above_cord(span, sim.tee)
    b = join_above_cord(span, sim.tee.snapshot_stream_a())
    assert [r.header for r in a.stream_a] == [r.header for r in b.stream_a]
    assert [r.header.hop_index for r in a.stream_a] == [1, 2, 3]
    assert a.missing_hops == b.missing_hops == ()
    snap = sim.tee.snapshot_stream_a()
    snap.clear()
    assert len(sim.tee.snapshot_stream_a()) == 6  # snapshot is a copy
