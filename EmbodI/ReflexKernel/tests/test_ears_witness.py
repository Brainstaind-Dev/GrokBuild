"""H-an (a): the ears witness record. Offline synthetic PCM only."""
from __future__ import annotations

import json
import threading
import time

import numpy as np

import reflexkernel.perception.auditory_bank_core as core
import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception import ears_witness as ew
from reflexkernel.perception.auditory_hop_tee import DEFAULT_QUEUE_HOPS, STREAM_A_LOG_HOPS, HopTee
from reflexkernel.perception.live_auditory_path import LiveAuditoryPath

HOP48 = 2400
KEYS = {"t", "ts", "run_id", "header", "ok", "reason", "hold", "envelope"}
HEADER_KEYS = {"provenance", "source_path", "session_id", "hop_index", "t_read"}


def audio(hops: int, amp: float = 0.3) -> np.ndarray:
    t = np.arange(hops * HOP48) / 48000.0
    left = amp * np.sin(2 * np.pi * 440.0 * t + 0.3)
    right = amp * np.sin(2 * np.pi * 660.0 * t + 0.7)
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


def make(frames):
    tee = HopTee(provenance="hardware", source_path="hw:ics43434_stereo")
    bus = ics.FakeI2SPCMBus(frames)
    ad = ics.ICS43434Stereo48kAdapter(bus, hop_tee=tee)
    assert ad.connect() is True
    return ad, tee


def rows(path):
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def run_witness(tee, tmp_path, steps_fn):
    w = ew.EarsWitness(tee, log_dir=tmp_path, run_stamp="20261229T000000Z", poll_s=0.005).start()
    steps_fn()
    time.sleep(0.05)
    w.stop()
    return w


def test_each_line_carries_header_ok_hold_envelope_and_no_samples(tmp_path):
    ad, tee = make(audio(30))
    w = run_witness(tee, tmp_path, lambda: [ad.step() for _ in range(30)])
    assert w.path.name == "ears_20261229T000000Z.jsonl"
    recs = rows(w.path)
    a = tee.snapshot_stream_a()
    assert [r["header"]["hop_index"] for r in recs] == [r.header.hop_index for r in a]
    assert any(r["ok"] for r in recs)
    for line, src in zip(recs, a):
        assert KEYS <= set(line)
        assert set(line["header"]) == HEADER_KEYS
        assert line["run_id"] == "20261229T000000Z"
        assert line["ok"] == src.ok and line["reason"] == src.reason
        if src.ok:
            assert line["hold"] == src.pattern["hold"]
            assert line["envelope"] == src.pattern["envelope"]
        else:
            assert line["hold"] is None and line["envelope"] is None
    text = w.path.read_text()
    for banned in ('"hop"', '"samples"', '"left"', '"right"', '"mono"', '"pcm"'):
        assert banned not in text


def test_gaps_are_written_as_gaps(tmp_path):
    ad, tee = make(audio(20))
    tee.publish_gap("READ_ERROR", "synthetic read error")
    w = run_witness(tee, tmp_path, lambda: [ad.step() for _ in range(10)])
    recs = rows(w.path)
    reasons = [r["reason"] for r in recs if not r["ok"]]
    assert "EAR_OPENED" in reasons
    assert "READ_ERROR" in reasons
    idx = [r["header"]["hop_index"] for r in recs]
    assert idx == sorted(idx) and len(idx) == len(set(idx))


def test_ears_absent_is_a_record_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setenv(ew.ENV_LOG_DIR, str(tmp_path))
    monkeypatch.setenv(ew.ENV_RUN_STAMP, "20261229T010101Z")
    ears = LiveAuditoryPath(resolve=lambda: (None, "no stereo input"))
    st = ears.start()
    assert st.state == "absent"
    w = ew.start_ears_witness(ears)
    assert w is not None
    w.stop()
    recs = rows(tmp_path / "ears_20261229T010101Z.jsonl")
    assert [r["reason"] for r in recs] == ["EARS_ABSENT"]
    assert recs[0]["ok"] is False


def test_stalled_writer_does_not_stall_the_ear(tmp_path):
    ad, tee = make(audio(DEFAULT_QUEUE_HOPS + 80))
    w = ew.EarsWitness(tee, log_dir=tmp_path, run_stamp="stall", poll_s=0.005)
    gate = threading.Event()
    real_write = w._write

    def blocked(line):
        gate.wait(10.0)
        real_write(line)

    w._write = blocked
    w.start()
    t0 = time.monotonic()
    for _ in range(DEFAULT_QUEUE_HOPS + 60):
        ad.step()
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    assert w._sub.overruns > 0  # the subscriber queue filled; the ear kept going
    heard = len([r for r in tee.snapshot_stream_a() if r.ok])
    assert heard > 0
    gate.set()
    time.sleep(0.1)
    w.stop()
    recs = rows(w.path)
    a = tee.snapshot_stream_a()
    # Recovered from Stream A: every record present, in order, no invented gap.
    assert [r["header"]["hop_index"] for r in recs] == [r.header.hop_index for r in a]
    assert len([r for r in tee.snapshot_stream_a() if r.ok]) == heard


def test_records_stream_a_dropped_become_a_tee_overrun_gap(tmp_path):
    ad, tee = make(audio(4))
    w = ew.EarsWitness(tee, log_dir=tmp_path, run_stamp="drop", poll_s=0.005)
    gate = threading.Event()
    real_write = w._write
    w._write = lambda line: (gate.wait(20.0), real_write(line))
    w.start()
    for i in range(STREAM_A_LOG_HOPS + 20):
        tee.publish_gap("READ_ERROR", "x")
    gate.set()
    time.sleep(0.1)
    w.stop()
    recs = rows(w.path)
    over = [r for r in recs if r["reason"] == "TEE_OVERRUN"]
    assert over, "dropped records must be recorded as a gap"
    a = tee.snapshot_stream_a()
    written = [r["header"]["hop_index"] for r in recs if r["reason"] != "TEE_OVERRUN" and r["header"]["hop_index"] < a[0].header.hop_index]
    assert over[0]["gap_hop_start"] == (max(written) + 1 if written else 0)
    covered = sum(r["gap_hop_end"] - r["gap_hop_start"] + 1 for r in over)
    assert covered + len(written) == a[0].header.hop_index  # every dropped record is accounted for
    assert over[0]["gap_hop_end"] == a[0].header.hop_index - 1
    assert recs[-1]["header"]["hop_index"] == a[-1].header.hop_index


def test_witness_does_not_change_stream_a(tmp_path):
    ad1, tee1 = make(audio(25))
    for _ in range(25):
        ad1.step()
    ad2, tee2 = make(audio(25))
    run_witness(tee2, tmp_path, lambda: [ad2.step() for _ in range(25)])
    s1 = [(r.header.hop_index, r.ok, r.reason, r.pattern) for r in tee1.snapshot_stream_a()]
    s2 = [(r.header.hop_index, r.ok, r.reason, r.pattern) for r in tee2.snapshot_stream_a()]
    assert s1 == s2
