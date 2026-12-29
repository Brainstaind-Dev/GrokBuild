"""H-aj waking hush and H-ak honest reconnect for the stereo ICS-43434 adapter.

Offline synthetic PCM only. The hush under test is the live adapter behavior.
"""
from __future__ import annotations

import numpy as np
import pytest

import reflexkernel.perception.auditory_bank_core as core
import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception.auditory_hop_tee import HopTee, segment_stream_b
from reflexkernel.types import ResidualReason

HOP48 = 2400


def audio(hops: int, freq: float = 440.0, amp: float = 0.3, dc: float = 0.0) -> np.ndarray:
    t = np.arange(hops * HOP48) / 48000.0
    left = amp * np.sin(2 * np.pi * freq * t + 0.3) + dc
    right = amp * np.sin(2 * np.pi * freq * 1.5 * t + 0.7) + dc
    # Keep every sample nonzero so no block looks like a dead bus.
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


def make(frames: np.ndarray):
    tee = HopTee(provenance="hardware", source_path="hw:ics43434_stereo")
    sub = tee.subscribe("stream_b")
    bus = ics.FakeI2SPCMBus(frames)
    ad = ics.ICS43434Stereo48kAdapter(bus, hop_tee=tee)
    assert ad.connect() is True
    return ad, bus, tee, sub


def assert_hushed(ad: ics.ICS43434Stereo48kAdapter) -> None:
    before = ad.bank_tick
    s = ad.step()
    assert s.ok is False
    assert s.pattern is None
    assert s.reason is None and s.error is None
    assert s.marker == "the ear opened"
    assert ad.last_stereo_hop is None
    assert ad.bank_tick == before


def collect(ad: ics.ICS43434Stereo48kAdapter, n: int):
    out = []
    for _ in range(n):
        s = ad.step()
        assert s.ok is True and s.pattern is not None and s.marker is None
        assert ad.last_stereo_hop is not None
        out.append(ad.last_stereo_hop)
    return out


def assert_same_audio(a, b) -> None:
    assert len(a) == len(b)
    for x, y in zip(a, b):
        for key in ("left", "right", "mono"):
            assert np.array_equal(getattr(x, key), getattr(y, key))
        assert x.ears_present == y.ears_present


def test_haj_first_four_hops_are_unfelt_and_fifth_passes():
    assert ics.WAKING_HUSH_HOPS == 4
    assert ics.WAKING_HUSH_HOPS * core.HOP / core.SAMPLE_RATE == pytest.approx(0.20)
    ad, _, tee, sub = make(audio(12, amp=0.5, dc=0.1))
    initial_bank = core.build_bank(provenance="hardware", source_path="hw:ics43434_stereo")

    for _ in range(4):
        assert_hushed(ad)
        assert ad.bank["hold"] == core.HOLD_EMPTY
        assert ad.bank["envelope"] == initial_bank["envelope"]

    recs = sub.drain()
    assert len(recs) == 1
    assert recs[0].is_gap and recs[0].hop is None
    assert recs[0].reason == "EAR_OPENED" and recs[0].error == "the ear opened"
    assert recs[0].header.source_path == "hw:ics43434_stereo"
    assert all(a.pattern is None for a in tee.snapshot_stream_a())

    collect(ad, 3)
    assert ad.bank_tick == 3
    felt = sub.drain()
    assert len(felt) == 3 and all(r.ok and not r.is_gap for r in felt)
    assert ad.bank["hold"] == core.HOLD_PRESENT
    assert len([r for r in tee.snapshot_stream_a() if r.reason == "EAR_OPENED"]) == 1


def test_haj_every_manual_open_starts_a_new_hush():
    ad, bus, _, sub = make(audio(30))
    for _ in range(4):
        assert_hushed(ad)
    collect(ad, 1)
    ad.close()
    assert ad.connect() is True
    for _ in range(4):
        assert_hushed(ad)
    collect(ad, 1)
    assert bus.open_calls == 2
    recs = sub.drain()
    assert [r.reason for r in recs] == ["EAR_OPENED", None, "EAR_OPENED", None]


@pytest.mark.parametrize("fault", [OSError("i2s glitch"), "overrun"])
def test_hak_reconnect_marks_gap_resets_stream_and_repeats_hush(fault):
    after = audio(12, freq=700.0, amp=0.2, dc=-0.05)

    def reconnected(before):
        ad, bus, _, sub = make(before)
        for _ in range(4):
            assert_hushed(ad)
        collect(ad, 2)
        assert ad._pending_n > 0  # samples left over from before the break
        sub.drain()
        ticks = ad.bank_tick

        bus.push_script(fault)
        # Replace the unread bus data: the break ends the old stream here.
        lost = before[:HOP48] if fault == "overrun" else before[:0]
        bus._frames = np.concatenate([lost, after])
        bus._pos = 0
        assert_hushed(ad)
        assert ad.reconnect_attempts == 1 and ad.connected
        for _ in range(3):
            assert_hushed(ad)
        assert ad.bank_tick == ticks
        out = collect(ad, 3)
        recs = sub.drain()
        assert [r.reason for r in recs] == ["READ_ERROR", "EAR_OPENED", None, None, None]
        assert all(r.is_gap and r.hop is None for r in recs[:2])
        assert recs[1].error == "the ear opened"
        assert all(r.ok for r in recs[2:])
        return out

    a = reconnected(audio(10, freq=300.0, amp=0.6, dc=0.2))
    b = reconnected(audio(10, freq=1200.0, amp=0.1, dc=-0.2))

    # A fresh adapter starts with one probe block, which is discarded by connect().
    fresh, _, _, _ = make(np.concatenate([after[:HOP48], after]))
    for _ in range(4):
        assert_hushed(fresh)
    expected = collect(fresh, 3)

    assert_same_audio(a, b)
    assert_same_audio(a, expected)


def test_hak_reconnect_during_partial_hush_restarts_hush_and_drops_partial_audio():
    after = audio(12, freq=900.0, amp=0.2)
    before = audio(2, freq=200.0, amp=0.6, dc=0.2)  # probe + first partial read
    ad, bus, _, sub = make(np.concatenate([before, after]))
    bus.push_script(None, OSError("break inside first hop"))

    for _ in range(4):
        assert_hushed(ad)
    out = collect(ad, 2)
    recs = sub.drain()
    assert [r.reason for r in recs] == [
        "EAR_OPENED", "READ_ERROR", "EAR_OPENED", None, None
    ]
    spans = segment_stream_b(recs)
    assert spans[-1].status != "gap_interrupted"
    assert spans[-1].hop_start == recs[3].hop_index

    fresh, _, _, _ = make(np.concatenate([after[:HOP48], after]))
    for _ in range(4):
        assert_hushed(fresh)
    assert_same_audio(out, collect(fresh, 2))


def test_hak_failed_reconnect_reports_fault_without_felt_sound():
    ad, bus, _, sub = make(audio(12))
    for _ in range(4):
        assert_hushed(ad)
    collect(ad, 1)
    sub.drain()
    bus.push_script(OSError("down"), OSError("still down"))
    s = ad.step()
    assert not s.ok and s.reason is ResidualReason.READ_ERROR and s.pattern is None
    assert ad.last_stereo_hop is None and not ad.connected
    assert ad.bank_tick == 1
    recs = sub.drain()
    assert all(r.is_gap and r.hop is None for r in recs)
    assert [r.reason for r in recs] == ["READ_ERROR", "EAR_OPENED", "READ_ERROR"]
