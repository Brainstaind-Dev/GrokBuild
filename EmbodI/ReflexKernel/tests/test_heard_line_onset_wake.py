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
from SensoryCortex.integration import experience_to_dict, reset_auditory_recall, try_create_cortex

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
    return experience_to_dict(update)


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


def test_w3_presence_held_steady_no_wake_storm_and_repeats_habituate():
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
        assert heard.AUDITORY_HABITUATION_COUNT == 1
        assert onset_reads == 1  # second onset habituated by the placeholder count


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
        assert res["experience"]["auditory"]["heard_line"] in ("heard: sound stopped", "heard: quiet")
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
