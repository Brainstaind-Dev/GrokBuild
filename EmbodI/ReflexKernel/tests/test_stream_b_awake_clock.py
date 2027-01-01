"""The 7-day fade counts only awake time (Bob, 2026-12-31 10:53 PM CT)."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from HIAgent.memory import heard_conversations as hc

DAY = 24.0 * 3600.0


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


class Machine:
    def __init__(self, tmp_path):
        self.path = tmp_path / "heard.json"
        self.wall = Clock(1_700_000_000.0)
        self.mono = Clock(100.0)

    def load(self):
        return hc.HeardConversationStore(
            self.path, clock=self.wall, monotonic_clock=self.mono
        , advance_awake_clock=True)

    def awake(self, seconds):
        self.mono.t += seconds
        self.wall.t += seconds

    def off(self, seconds):
        self.wall.t += seconds
        self.mono.t = 5.0  # a new process has an unrelated monotonic origin

    def disk(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def texts(self):
        return [c["utterances"][0]["text"] for c in self.disk()["conversations"]]


def test_a_memory_survives_thirty_days_off(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    store.record_utterance("remember this")
    m.awake(DAY)
    store.close()

    m.off(30 * DAY)
    again = m.load()
    assert again.prune_faded() == 0
    again.start_pruning()
    try:
        assert m.texts() == ["remember this"]
        assert m.disk()["awake_seconds"] == DAY
        assert again.recall()["conversations"][0]["awake_anchor"] == 0.0
    finally:
        again.close()


def test_b_fades_after_seven_awake_days_across_sessions(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    store.record_utterance("seven awake days")

    for session in range(2):
        m.awake(2.5 * DAY)
        assert store.prune_faded() == 0
        store.close()
        m.off(20 * DAY)
        store = m.load()
        assert m.texts() == ["seven awake days"]
        assert m.disk()["awake_seconds"] == (session + 1) * 2.5 * DAY

    m.awake(2 * DAY - 1)
    assert store.prune_faded() == 0
    m.awake(1)
    # The third session reaches 7 awake days. Persist on shutdown; the next
    # load removes it using saved awake time only.
    store.close()
    m.off(30 * DAY)
    loaded = m.load()
    assert m.texts() == []
    assert loaded.recall()["count"] == 0


def test_b_third_session_fades_without_restart(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    store.record_utterance("fade in third session")
    for session in range(3):
        m.awake(2.5 * DAY)
        removed = store.prune_faded()
        assert removed == (1 if session == 2 else 0)
        store.close()
        m.off(10 * DAY)
        if session < 2:
            store = m.load()
    assert m.texts() == []


def test_c_crash_loses_only_awake_time_since_last_checkpoint(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    store.record_utterance("survive crash")

    calls = []
    checkpointed = threading.Event()
    tick = threading.Event()
    finish = threading.Event()
    original = store.checkpoint

    def checkpoint():
        original()
        checkpointed.set()

    store.checkpoint = checkpoint

    def timer_wait(stop, interval):
        calls.append(interval)
        tick.wait(10)
        tick.clear()
        return finish.is_set() or stop.is_set()

    store.start_checkpointing(timer_wait=timer_wait)
    try:
        m.awake(6 * DAY)
        tick.set()
        assert checkpointed.wait(10)
        assert calls[0] == hc.AWAKE_CLOCK_CHECKPOINT_S == 60.0
        assert m.disk()["awake_seconds"] == 6 * DAY

        m.awake(DAY - hc.AWAKE_CLOCK_CHECKPOINT_S)
        original()  # any store write checkpoints the awake clock
        # More awake time passes, then the process crashes. No close() is called.
        m.awake(hc.AWAKE_CLOCK_CHECKPOINT_S - 1)
        crashed = tmp_path / "crash"
        crashed.mkdir()
        (crashed / "heard.json").write_bytes(m.path.read_bytes())
    finally:
        finish.set()
        tick.set()
        store.stop_pruning()
        # Drop only the lock, as the OS does for a crashed process; do not save.
        with store._lock:
            store._closed = True
            store._release_owner_lock()

    m.path.write_bytes((crashed / "heard.json").read_bytes())
    m.off(30 * DAY)
    resumed = m.load()
    assert m.texts() == ["survive crash"]
    durable = 7 * DAY - hc.AWAKE_CLOCK_CHECKPOINT_S
    assert resumed.awake_seconds() == durable
    # The unsaved awake time is discarded, so the memory fades slightly later.
    m.awake(1)
    assert resumed.prune_faded() == 0
    resumed.checkpoint()
    assert m.disk()["awake_seconds"] == durable + 1
    m.awake(hc.AWAKE_CLOCK_CHECKPOINT_S - 2)
    assert resumed.prune_faded() == 0
    m.awake(1)
    assert resumed.prune_faded() == 1


def test_d_recall_restarts_awake_week(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    by_query = store.record_utterance("garden query")
    store.close_on_gap()
    by_id = store.record_utterance("direct opening")
    store.close_on_gap()
    store.record_utterance("only listed")

    m.awake(5 * DAY)
    store.recall()
    store.recall(query="garden")
    store.recall(conversation_id=by_id.id)
    anchors = {c["id"]: c["awake_anchor"] for c in m.disk()["conversations"]}
    assert anchors[by_query.id] == 5 * DAY
    assert anchors[by_id.id] == 5 * DAY
    store.close()

    m.off(30 * DAY)
    store = m.load()
    m.awake(3 * DAY)
    assert store.prune_faded() == 1
    assert m.texts() == ["garden query", "direct opening"]
    m.awake(4 * DAY - 1)
    assert store.prune_faded() == 0
    m.awake(1)
    assert store.prune_faded() == 2


def test_e_significant_keeps_never_fade_across_awake_sessions(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    whole = store.record_utterance("whole keep")
    store.mark_significant(whole.id)
    store.close_on_gap()
    source = store.record_utterance("span keep")
    store.mark_significant(source.id, utterance_range=[0, 0])
    store.close()

    for _ in range(2):
        m.off(30 * DAY)
        store = m.load()
        m.awake(30 * DAY)
        store.prune_faded()
        store.close()

    remaining = m.disk()["conversations"]
    assert [c["utterances"][0]["text"] for c in remaining] == ["whole keep", "span keep"]
    assert all(c["significant"] and "awake_anchor" in c for c in remaining)


def test_f_migrated_records_get_current_anchor_and_never_fade_at_load(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    store.record_utterance("anchored")
    store.close_on_gap()
    store.record_utterance("legacy")
    m.awake(2 * DAY)
    store.close()

    raw = m.disk()
    raw["awake_seconds"] = 2 * DAY
    legacy = raw["conversations"][1]
    legacy.pop("awake_anchor", None)
    legacy["last_touched_at"] = m.wall.t - 365 * DAY
    m.path.write_text(json.dumps(raw), encoding="utf-8")

    m.off(100 * DAY)
    store = m.load()
    migrated = m.disk()["conversations"]
    assert m.texts() == ["anchored", "legacy"]
    assert migrated[0]["awake_anchor"] == 0.0
    assert migrated[1]["awake_anchor"] == 2 * DAY

    m.awake(5 * DAY)
    assert store.prune_faded() == 1
    assert m.texts() == ["legacy"]
    m.awake(2 * DAY)
    assert store.prune_faded() == 1
    assert m.texts() == []


def test_f_legacy_file_without_awake_clock_is_migrated(tmp_path):
    m = Machine(tmp_path)
    store = m.load()
    store.record_utterance("entirely legacy")
    store.close()
    raw = m.disk()
    raw.pop("awake_seconds", None)
    raw["version"] = 1
    for c in raw["conversations"]:
        c.pop("awake_anchor", None)
    m.path.write_text(json.dumps(raw), encoding="utf-8")

    m.off(365 * DAY)
    store = m.load()
    assert store.prune_faded() == 0
    assert m.texts() == ["entirely legacy"]
    assert m.disk()["awake_seconds"] == 0.0
    assert m.disk()["conversations"][0]["awake_anchor"] == 0.0
