"""F1/F2: the auditory onset cue must reach the HI through the real Saddle path.

F1: the Saddle background tick feeds the cortex through experience_to_dict,
which drains live mind items and takes onset cues. The HI reads
GET /api/v1/experience later and may never see "auditory onset".
F2: recall paths call experience_to_dict on past updates.

Offline only: fake audio bus, no I2C, no Pi. The background tick is enabled
(tick_hz=5.0) and confirmed alive, then paused so the test drives the same
tick function deterministically, with no sleeps.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.config import load_config
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.live_auditory_path import LiveAuditoryPath
from SensoryCortex import heard
from SensoryCortex.integration import experience_to_dict, reset_auditory_recall, try_create_cortex

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from reflexkernel.interface import server as srv  # noqa: E402

from HIAgent.loop.agent import HigherIntelligenceAgent  # noqa: E402
from HIAgent.config import HIAgentConfig  # noqa: E402

SR = 48000
HOP48 = 2400


def seg(hops, amp):
    t = np.arange(hops * HOP48) / SR
    if amp == 0.0:
        left = np.full_like(t, 1e-6)
        right = np.full_like(t, -1e-6)
    else:
        left = amp * np.sin(2 * np.pi * 440 * t + 0.2)
        right = amp * 0.5 * np.sin(2 * np.pi * 660 * t + 0.4)
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


class Ears:
    def __init__(self, frames):
        reset_auditory_recall()
        heard.reset_heard_state()
        self.path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(frames))

    def __enter__(self):
        assert self.path.start().state == "listening"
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


def _pause_tick(app):
    st = app.state.tick_state
    thread = st.get("thread")
    assert thread is not None and thread.is_alive(), "background tick must be on"
    st["stop"].set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def _saddle():
    kernel = ReflexKernel(load_config())
    kernel.cfg.interface.server.enable_rate_limit = False
    app = srv.create_app(kernel, kernel.cfg.interface.server, tick_hz=5.0)
    return kernel, app, {"X-API-Key": kernel.cfg.interface.server.api_key}


def _delta(resp):
    return str(((resp.get("experience") or {}).get("delta_from_last")) or "")


def test_f1_onset_between_hi_reads_reaches_hi_once_through_saddle_tick():
    kernel, app, headers = _saddle()
    agent = HigherIntelligenceAgent(HIAgentConfig())
    frames = np.concatenate([seg(30, 0.0), seg(40, 0.5)])
    with TestClient(app) as client:
        _pause_tick(app)
        drive = app.state._drive_abstraction_and_feed
        with Ears(frames) as e:
            first = client.get("/api/v1/experience", headers=headers).json()
            assert first.get("ok") is True
            agent._track_arousal(first)
            agent.should_wake(first)
            agent._track_arousal(first)

            e.step(20)  # ear opened, then quiet
            for _ in range(4):
                drive(1)
            quiet = client.get("/api/v1/experience", headers=headers).json()
            agent._track_arousal(quiet)

            e.step(30)  # quiet -> sound: the onset happens between HI reads
            for _ in range(6):
                drive(1)  # ticks drain the ear and overwrite the cached experience

            hi = client.get("/api/v1/experience", headers=headers).json()
            later = client.get("/api/v1/experience", headers=headers).json()
            for _ in range(3):
                drive(1)
            later2 = client.get("/api/v1/experience", headers=headers).json()

    delivered = [_delta(hi), _delta(later), _delta(later2)]
    count = sum(d.count("auditory onset") for d in delivered)
    assert "auditory onset" in _delta(hi), f"HI read missed the onset cue: {delivered}"
    assert count == 1, f"cue must be delivered exactly once: {delivered}"
    assert agent.should_wake(hi) is True


def test_f1_bench_snapshot_never_takes_waiting_onset_cue():
    kernel, app, headers = _saddle()
    frames = np.concatenate([seg(30, 0.0), seg(40, 0.5)])
    with TestClient(app) as client:
        _pause_tick(app)
        drive = app.state._drive_abstraction_and_feed
        with Ears(frames) as e:
            e.step(20)  # ear opened, then quiet
            drive(1)
            quiet = client.get("/api/v1/experience", headers=headers).json()
            assert "auditory onset" not in _delta(quiet)

            e.step(30)  # quiet -> sound
            drive(1)  # the tick observes the onset; its cue waits for the HI
            drive(1)

            for _ in range(3):
                snap = client.get("/api/v1/afferent/snapshot", headers=headers)
                assert snap.status_code == 200
                assert snap.json()["ok"] is True
                assert "auditory onset" not in snap.text

            hi = client.get("/api/v1/experience", headers=headers).json()

            snap = client.get("/api/v1/afferent/snapshot", headers=headers)
            assert snap.status_code == 200
            assert "auditory onset" not in snap.text

            drive(1)
            later = client.get("/api/v1/experience", headers=headers).json()

    delivered = [_delta(hi), _delta(later)]
    assert "auditory onset" in _delta(hi), f"snapshot took the onset cue: {delivered}"
    assert sum(d.count("auditory onset") for d in delivered) == 1, f"cue must be delivered exactly once: {delivered}"


def _past_update():
    cortex = try_create_cortex(mode="embedded")
    update = cortex.process_coherent_input(
        {"sensations": [], "body_state": {}, "affective": {"valence": 0.0, "arousal": 0.1}},
        force=True,
    )
    return cortex, update


def _live_pending(path):
    sub = path._mind_sub
    with sub._sub.lock:
        return len(sub._sub.queue)


def test_f2_recall_does_not_drain_live_items_or_take_cues():
    frames = np.concatenate([seg(30, 0.0), seg(40, 0.5)])
    with Ears(frames) as e:
        cortex, past = _past_update()
        experience_to_dict(past)  # a live read establishes state
        e.step(20)
        experience_to_dict(past)
        e.step(30)  # onset now pending in the live mind queue
        pending_before = _live_pending(e.path)
        assert pending_before > 0

        # cortex.recall() filters by arousal; the recall callers convert whatever
        # past updates they are handed, so convert the stored past updates.
        past_updates = list(cortex.recall(max_age_minutes=20)) or list(cortex.memory.short_term)
        assert past_updates
        recalled = [experience_to_dict(u, attach_auditory=False) for u in past_updates]
        recalled += _public_recalls(cortex, past_updates)
        assert _live_pending(e.path) == pending_before, "recall drained live mind items"
        for item in recalled:
            aud = (item or {}).get("auditory")
            assert not (isinstance(aud, dict) and aud.get("heard_line")), "past experience carries live heard line"
            assert "auditory onset" not in str((item or {}).get("delta_from_last"))

        from SensoryCortex.integration import deliver_auditory_cues

        live = deliver_auditory_cues(experience_to_dict(past))
        assert "auditory onset" in str(live.get("delta_from_last")), "recall took the pending cue"


def _public_recalls(cortex, past_updates):
    """embedded recall() and MCP cortex_recall, with recall() returning the stored past updates."""
    import json

    from HIAgent.body.embedded import EmbeddedBodyBackend
    from reflexkernel import mcp_server

    out = []
    be = EmbeddedBodyBackend.__new__(EmbeddedBodyBackend)
    be._require = lambda: None
    be._cortex = type("C", (), {"recall": lambda self, max_age_minutes=20: list(past_updates)})()
    out += EmbeddedBodyBackend.recall(be)["items"]

    saved = mcp_server._SESSION
    mcp_server._SESSION = type("S", (), {"cortex": lambda self: type("C", (), {"recall": lambda self, max_age_minutes=20: list(past_updates)})()})()
    try:
        out += json.loads(mcp_server.cortex_recall())["items"]
    finally:
        mcp_server._SESSION = saved
    return out
