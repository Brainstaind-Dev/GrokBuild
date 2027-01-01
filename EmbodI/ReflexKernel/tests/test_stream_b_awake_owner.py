"""Only the locked live-body owner advances and writes the awake clock."""
from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from HIAgent.memory import heard_conversations as hc

DAY = 86400.0


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def saved(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_opening_read_only_adds_no_awake_time(tmp_path, monkeypatch):
    path = tmp_path / "heard.json"
    clock = Clock()
    owner = hc.HeardConversationStore(path, monotonic_clock=clock, advance_awake_clock=True)
    owner.record_utterance("stored words")
    clock.t += DAY
    owner.close()
    before = path.read_bytes()

    reader = hc.HeardConversationStore(path, monotonic_clock=clock)
    assert reader.advance_awake_clock is False
    clock.t += 30 * DAY
    assert reader.awake_seconds() == DAY
    reader.start_pruning()
    assert reader.prune_faded() == 0
    reader.checkpoint()
    listed = reader.recall()
    assert listed["conversations"][0]["utterances"][0]["text"] == "stored words"
    reader.close()
    assert path.read_bytes() == before

    monkeypatch.setenv(hc.ENV_HEARD_CONVERSATIONS_PATH, str(path))
    hc.reset_default_heard_conversation_store()
    try:
        default = hc.default_heard_conversation_store()
        assert default.advance_awake_clock is False
        default.close()
    finally:
        hc.reset_default_heard_conversation_store()
    assert path.read_bytes() == before


def test_read_only_store_cannot_overwrite_owner(tmp_path):
    path = tmp_path / "heard.json"
    clock = Clock()
    owner = hc.HeardConversationStore(path, monotonic_clock=clock, advance_awake_clock=True)
    try:
        owner.record_utterance("first words")
        reader = hc.HeardConversationStore(path, monotonic_clock=clock)
        clock.t += 10
        owner.record_utterance("second words")
        before = path.read_bytes()

        assert [u["text"] for u in reader.recall()["conversations"][0]["utterances"]] == [
            "first words", "second words"
        ]
        with pytest.raises(RuntimeError, match="does not own"):
            reader.record_utterance("intruding words")
        recalled = reader.recall(query="first")
        assert recalled["ok"] is True
        assert recalled["recall_resets_fade"] is False
        assert "did not reset" in recalled["warning"]
        assert path.read_bytes() == before
    finally:
        owner.close()


def test_second_owner_is_refused_while_first_holds_lock(tmp_path, caplog):
    path = tmp_path / "heard.json"
    clock = Clock()
    first = hc.HeardConversationStore(path, monotonic_clock=clock, advance_awake_clock=True)
    try:
        assert first.advance_awake_clock is True
        first.record_utterance("owned words")
        with caplog.at_level(logging.WARNING):
            second = hc.HeardConversationStore(
                path, monotonic_clock=clock, advance_awake_clock=True
            )
        assert second.advance_awake_clock is False
        assert any("refus" in r.getMessage().lower() for r in caplog.records)

        clock.t += 20
        assert second.awake_seconds() == 0
        second.checkpoint()
        second.close()
        assert saved(path)["awake_seconds"] == 0
        first.checkpoint()
        assert saved(path)["awake_seconds"] == 20
    finally:
        first.close()

    third = hc.HeardConversationStore(path, monotonic_clock=clock, advance_awake_clock=True)
    try:
        assert third.advance_awake_clock is True
        assert third.awake_seconds() == 20
    finally:
        third.close()


def test_lock_is_released_when_owner_process_crashes(tmp_path):
    path = tmp_path / "heard.json"
    code = """
import sys
sys.path[:0] = [sys.argv[2], sys.argv[2] + "/EmbodI/ReflexKernel/src"]
from HIAgent.memory.heard_conversations import HeardConversationStore
store = HeardConversationStore(sys.argv[1], advance_awake_clock=True)
store.record_utterance("before crash")
print("ready" if store.advance_awake_clock else "refused", flush=True)
sys.stdin.readline()
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(path), str(ROOT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        blocked = hc.HeardConversationStore(path, advance_awake_clock=True)
        assert blocked.advance_awake_clock is False
        blocked.close()

        proc.kill()  # crash: no clean shutdown
        proc.wait(timeout=10)

        clock = Clock()
        new = hc.HeardConversationStore(path, monotonic_clock=clock, advance_awake_clock=True)
        try:
            assert new.advance_awake_clock is True
            durable = saved(path)["awake_seconds"]
            assert new.awake_seconds() == durable
            clock.t += 5
            new.checkpoint()
            assert saved(path)["awake_seconds"] == durable + 5
            assert saved(path)["conversations"][0]["utterances"][0]["text"] == "before crash"
        finally:
            new.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_live_body_claims_ownership_and_replaces_an_earlier_reader(tmp_path, monkeypatch):
    path = tmp_path / "heard.json"
    monkeypatch.setenv(hc.ENV_HEARD_CONVERSATIONS_PATH, str(path))
    hc.reset_default_heard_conversation_store()
    try:
        reader = hc.default_heard_conversation_store()
        assert reader.advance_awake_clock is False
        owner = hc.open_owned_heard_conversation_store()
        assert owner.advance_awake_clock is True
        assert hc.default_heard_conversation_store() is owner
        assert hc.open_owned_heard_conversation_store() is owner
        owner.record_utterance("live words")
    finally:
        hc.close_default_heard_conversation_store()
