"""PR C: heard line (H-ao a) and onset wake (H-ap b), W1-W6.

Offline synthetic PCM through the live LiveAuditoryPath and the real
SensoryCortex experience dict. No I2C, no Pi.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception.live_auditory_path import LiveAuditoryPath
from SensoryCortex import heard
from SensoryCortex.integration import deliver_auditory_cues, experience_to_dict, reset_auditory_recall, try_create_cortex

from HIAgent.llm.prompts import extract_feel_line, format_body_update, pulse_user_message
from HIAgent.loop.agent import HigherIntelligenceAgent as HIAgent

SR = 48000
HOP48 = 2400


def seg(hops: int, amp: float) -> np.ndarray:
    t = np.arange(hops * HOP48) / SR
    left = amp * np.sin(2 * np.pi * 440 * t + 0.2)
    right = amp * 0.5 * np.sin(2 * np.pi * 660 * t + 0.4)
    if amp == 0.0:
        # quiet, but not a stuck all-zero (dead) bus
        left = np.full_like(t, 1e-6)
        right = np.full_like(t, -1e-6)
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


def experience():
    cortex = try_create_cortex(mode="embedded")
    update = cortex.process_coherent_input(
        {"sensations": [], "body_state": {}, "affective": {"valence": 0.0, "arousal": 0.1}},
        force=True,
    )
    # The HI reads through an HI-facing feel, which delivers waiting onset cues.
    return deliver_auditory_cues(experience_to_dict(update))


class Ears:
    """Drive the adapter synchronously through the live path's mind subscription."""

    def __init__(self, frames, script=None):
        reset_auditory_recall()
        heard.reset_heard_state()
        self.bus = ics.FakeI2SPCMBus(frames, script=script) if script else ics.FakeI2SPCMBus(frames)
        self.path = LiveAuditoryPath(bus=self.bus)
        self.adapter = None

    def __enter__(self):
        st = self.path.start()
        assert st.state == "listening", st
        self.path._stop.set()
        self.path._thread.join(timeout=5)
        self.adapter = self.path.adapter
        return self

    def step(self, n):
        for _ in range(n):
            self.adapter.step()

    def __exit__(self, *a):
        self.path.stop()
        heard.reset_heard_state()


def feel():
    exp = experience()
    return {"ok": True, "experience": exp}


def wake(agent, res):
    w = agent.should_wake(res)
    agent._track_arousal(res)
    return w


def agent():
    from HIAgent.config import HIAgentConfig

    return HIAgent(HIAgentConfig())


QUIET = 0.0
TONE = 0.5


def test_heard_line_reaches_rendered_prompt_beside_unchanged_feel_line():
    frames = np.concatenate([seg(20, QUIET), seg(20, TONE)])
    with Ears(frames) as e:
        e.step(12)
        res = feel()
        before = extract_feel_line(res)
        body = format_body_update(res)
        lines = body.split("\n")
        assert lines[0] == "BODY UPDATE: " + before
        assert lines[1].startswith("heard: ")
        assert extract_feel_line(res) == before
        prompt = pulse_user_message(body)
        assert "\nheard: " in prompt
        for bad in ("felt", "skin", "ear_L", "ear_R", "dB"):
            assert bad not in lines[1]
        assert not any(ch.isdigit() for ch in lines[1])
        print("PROMPT_EXCERPT:\n" + "\n".join(prompt.split("\n")[:2]))


def test_registry_feel_carries_heard_line_and_same_feel_line():
    from HIAgent.tools.registry import ToolRegistry

    frames = seg(30, TONE)
    with Ears(frames) as e:
        e.step(12)
        raw = feel()
        reg = ToolRegistry.__new__(ToolRegistry)
        reg.feed = None
        reg.backend = type("B", (), {"feel": lambda self, force=False: raw})()
        out = ToolRegistry._feel(reg)
        assert out["feel_line"] == extract_feel_line(raw)
        assert out["heard_line"].startswith("heard: ")


def test_ears_off_prompt_and_delta_unchanged():
    res = feel()
    assert "auditory" not in res["experience"]
    assert "heard" not in format_body_update(res)


def test_w1_quiet_room_ear_opened_does_not_wake():
    a = agent()
    with Ears(seg(30, QUIET)) as e:
        wake(a, feel())  # first pulse door, as on any first experience
        e.step(2)
        res = feel()
        held = res["experience"]["auditory"]["held"]
        assert any(h.get("reason") == "EAR_OPENED" for h in held)
        assert "auditory" not in str(res["experience"].get("delta_from_last"))
        assert wake(a, res) is False
        e.step(20)
        res = feel()
        assert res["experience"]["auditory"]["heard_line"] == "heard: quiet"
        assert wake(a, res) is False


def test_w2_quiet_then_presence_wakes_once_on_edge():
    a = agent()
    with Ears(np.concatenate([seg(20, QUIET), seg(30, TONE)])) as e:
        wake(a, feel())
        e.step(16)
        assert wake(a, feel()) is False
        wakes = 0
        for _ in range(30):
            e.step(1)
            res = feel()
            if "auditory onset" in str(res["experience"].get("delta_from_last")):
                wakes += 1
            wake(a, res)
        assert wakes == 1
        assert res["experience"]["auditory"]["heard_line"] == "heard: a sound present"


def test_w3_presence_held_steady_no_wake_storm_and_short_pause_no_rewake():
    a = agent()
    frames = np.concatenate([seg(20, QUIET), seg(20, TONE), seg(20, QUIET), seg(20, TONE)])
    with Ears(frames) as e:
        wake(a, feel())
        e.step(16)
        feel()
        onset_reads = 0
        steady_wakes = 0
        for i in range(64):
            e.step(1)
            res = feel()
            cue = "auditory onset" in str(res["experience"].get("delta_from_last"))
            if cue:
                onset_reads += 1
            if 20 <= i < 34 and wake(a, res) and cue:
                steady_wakes += 1
            else:
                wake(a, res)
        assert steady_wakes == 0
        assert not hasattr(heard, "AUDITORY_HABITUATION_COUNT")
        assert onset_reads == 1  # second onset follows ~1 s of quiet, inside the 20 s pause


def test_w4_presence_then_quiet_wakes_only_if_omission_wakes():
    assert heard.AUDITORY_OMISSION_WAKES is False
    a = agent()
    with Ears(np.concatenate([seg(20, QUIET), seg(20, TONE), seg(30, QUIET)])) as e:
        wake(a, feel())
        e.step(16)
        feel()
        e.step(20)
        feel()
        e.step(30)
        res = feel()
        delta = str(res["experience"].get("delta_from_last"))
        assert "auditory" not in delta
        assert res["experience"]["auditory"]["heard_line"] == "heard: quiet, presence held"
        assert wake(a, res) is False


def test_w5_gap_after_presence_never_wakes_as_quiet():
    a = agent()
    with Ears(np.concatenate([seg(20, QUIET), seg(60, TONE)])) as e:
        wake(a, feel())
        e.step(16)
        feel()
        e.step(20)
        res = feel()
        assert res["experience"]["auditory"]["heard_line"] == "heard: a sound present"
        wake(a, res)
        e.adapter.hop_tee.publish_gap("READ_ERROR", "synthetic")
        res = feel()
        assert res["experience"]["auditory"]["heard_line"] == "heard: ears not reached"
        assert "auditory" not in str(res["experience"].get("delta_from_last"))
        assert wake(a, res) is False
        e.step(5)
        res = feel()
        # presence resumes after the gap: not a quiet->present edge
        assert "auditory onset" not in str(res["experience"].get("delta_from_last"))


def test_w5_ears_absent_is_not_reached_and_does_not_wake():
    reset_auditory_recall()
    heard.reset_heard_state()
    path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(seg(4, TONE), fail_open=True))
    assert path.start().state == "absent"
    try:
        res = feel()
        assert res["experience"]["auditory"]["heard_line"] == "heard: ears not reached"
        assert "auditory" not in str(res["experience"].get("delta_from_last"))
    finally:
        path.stop()


def test_w6_touch_and_hearing_edges_stay_separate():
    a = agent()
    with Ears(np.concatenate([seg(20, QUIET), seg(30, TONE)])) as e:
        wake(a, feel())
        e.step(16)
        feel()
        e.step(24)
        res = feel()
        exp = res["experience"]
        assert "auditory onset" in exp["delta_from_last"]
        # touch's own words are preserved in front of the auditory cue
        assert exp["delta_from_last"].split(";")[0].strip() != "auditory onset"
        assert all(s.get("modality") != "auditory" for s in exp.get("salient_sensations") or [])
        touch_only = {"ok": True, "experience": dict(exp, delta_from_last="new contact", auditory=None)}
        assert a.should_wake(touch_only) is True
        hearing_only = {"ok": True, "experience": dict(exp, delta_from_last="stable; auditory onset")}
        assert a.should_wake(hearing_only) is True
        neither = {"ok": True, "experience": dict(exp, delta_from_last="stable")}
        assert a.should_wake(neither) is False


# ---- revision 12-30: re-attention, held presence, gaps, seam -----------------

def hop(i, hold):
    return {"kind": "hop", "hold": hold, "hop_index": i}


def gap(i, reason="READ_ERROR"):
    return {"kind": "gap", "reason": reason, "hop_index": i}


class Timeline:
    """Feed heard state on the hop timeline (hop_index), no audio, no sleeps."""

    def __init__(self):
        heard.reset_heard_state()
        heard.set_presence_source(None)
        self.i = 0
        self.cues = 0

    def run(self, n, kind, hold=None, reason="READ_ERROR"):
        items = []
        for _ in range(n):
            items.append(gap(self.i, reason) if kind == "gap" else hop(self.i, hold))
            self.i += 1
        self.cues += heard.observe_auditory(items).count(heard.WAKE_CUE_ONSET)

    def line(self):
        return heard.current_heard_line()


def secs(s):
    return int(round(s / heard.HOP_SECONDS))


def started():
    t = Timeline()
    t.run(1, "gap", reason="EAR_OPENED")
    t.run(secs(5), "hop", "empty")
    t.run(secs(2), "hop", "present")
    assert t.cues == 1  # first onset after the ear opens always wakes
    return t


def test_onset_after_more_than_20s_quiet_rewakes_within_20s_does_not():
    assert heard.AUDITORY_CONVERSATION_PAUSE_S == 20.0
    t = started()
    t.run(secs(15), "hop", "empty")
    t.run(secs(1), "hop", "present")
    assert t.cues == 1
    t.run(secs(20), "hop", "empty")
    t.run(secs(1), "hop", "present")
    assert t.cues == 1  # exactly 20 s is not longer than 20 s
    t.run(secs(20) + 1, "hop", "empty")
    t.run(secs(1), "hop", "present")
    assert t.cues == 2


def test_25_minutes_quiet_after_sound_keeps_presence():
    t = started()
    t.run(secs(25 * 60), "hop", "empty")
    assert t.line() == "heard: quiet, presence held"
    assert t.cues == 1


def test_presence_lapses_after_30_minutes_quiet_without_wake():
    assert heard.AUDITORY_PRESENCE_HOLD_S == 1800.0
    t = started()
    t.run(secs(30 * 60) - 1, "hop", "empty")
    assert t.line() == "heard: quiet, presence held"
    t.run(1, "hop", "empty")
    assert t.line() == "heard: quiet"
    assert t.cues == 1
    assert heard.AUDITORY_OMISSION_WAKES is False


def test_gap_mid_quiet_does_not_end_presence_and_is_not_quiet():
    t = started()
    t.run(secs(20 * 60), "hop", "empty")
    t.run(secs(20 * 60), "gap", reason="TEE_OVERRUN")
    assert t.line() == "heard: ears not reached"
    t.run(secs(15 * 60), "hop", "empty")
    # restart after gap: 15 min < 30 min, presence still held even though
    # 20 + 15 min of quiet hops have passed
    assert t.line() == "heard: quiet, presence held"
    t.run(secs(15 * 60), "hop", "empty")
    assert t.line() == "heard: quiet"
    assert t.cues == 1


def test_gap_time_is_not_quiet_for_reattention():
    t = started()
    t.run(secs(15), "hop", "empty")
    t.run(secs(60), "gap")
    t.run(secs(10), "hop", "empty")
    t.run(1, "hop", "present")
    assert t.cues == 1  # quiet restarted after the gap: 10 s < 20 s


def test_no_presence_before_first_sound():
    t = Timeline()
    t.run(1, "gap", reason="EAR_OPENED")
    assert t.line() == "heard: ear opened"
    t.run(secs(60), "hop", "empty")
    assert t.line() == "heard: quiet"
    assert t.cues == 0


def test_presence_seam_fake_confirmer_changes_wording():
    class FakeConfirmer:
        def confirm_presence(self):
            return True

    assert heard.NoPresenceConfirmation().confirm_presence() is False
    t = started()
    t.run(secs(60), "hop", "empty")
    assert t.line() == "heard: quiet, presence held"
    heard.set_presence_source(FakeConfirmer())
    try:
        assert t.line() == "heard: quiet, someone still here"
    finally:
        heard.set_presence_source(None)
    assert t.line() == "heard: quiet, presence held"
    for bad in ("felt", "skin", "ear_L", "ear_R"):
        assert bad not in t.line()
