"""Mind-chosen kept sounds: bounded 48 kHz stereo pre-roll, keep_sound, recall_sound.

Offline synthetic PCM only. No I2C, no Pi, no sleeps.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.config import load_config
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception import kept_sounds as ks
from reflexkernel.perception.live_auditory_path import LiveAuditoryPath
from SensoryCortex import heard
from SensoryCortex.integration import (
    deliver_auditory_cues,
    experience_to_dict,
    reset_auditory_recall,
    try_create_cortex,
)

from HIAgent.body.embedded import EmbeddedBodyBackend
from HIAgent.config import HIAgentConfig
from HIAgent.tools.registry import ToolRegistry
from HIAgent.tools.schemas import build_xai_tools

SR = 48000
HOP48 = 2400


def seg(hops: int, amp: float) -> np.ndarray:
    t = np.arange(hops * HOP48) / SR
    if amp == 0.0:
        left = np.full_like(t, 1e-6)
        right = np.full_like(t, -1e-6)
    else:
        left = amp * np.sin(2 * np.pi * 440.0 * t + 0.2)
        right = amp * 0.5 * np.sin(2 * np.pi * 660.0 * t + 0.4)
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


class Ears:
    def __init__(self, frames: np.ndarray, *, clip_seconds: float = ks.KEPT_SOUND_CLIP_S):
        reset_auditory_recall()
        heard.reset_heard_state()
        self.path = LiveAuditoryPath(
            bus=ics.FakeI2SPCMBus(frames), clip_seconds=clip_seconds
        )
        self.adapter = None

    def __enter__(self):
        assert self.path.start().state == "listening"
        self.path._stop.set()
        self.path._thread.join(timeout=5)
        self.adapter = self.path.adapter
        return self

    def step(self, n: int) -> None:
        for _ in range(n):
            self.adapter.step()

    def __exit__(self, *a):
        self.path.stop()
        heard.reset_heard_state()


def _read_wav_pcm(wav_path: Path):
    with wave.open(str(wav_path), "rb") as wf:
        params = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes())
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").reshape(-1, params[0])
    return params, arr


def test_keep_sound_writes_wav_matching_preroll_sha_and_moment(tmp_path):
    frames = np.concatenate([seg(20, 0.0), seg(20, 0.5), seg(20, 0.0)])
    with Ears(frames) as e:
        e.step(55)
        expected_pcm = np.concatenate([arr for _, arr in e.path.pre_roll.snapshot()], axis=0)
        res = ks.keep_sound(note="bright tone then quiet", keep_dir=tmp_path)

    assert res["ok"] is True
    rec = res["kept"]
    clip = rec["clip"]
    wav_path = Path(clip["path"])
    sha_path = Path(clip["sha256_path"])
    json_path = wav_path.with_suffix(".json")

    assert wav_path.is_file() and sha_path.is_file() and json_path.is_file()
    assert wav_path.parent == tmp_path
    assert wav_path.name.endswith(f"_{rec['id']}.wav")

    (ch, sw, sr, nframes), wav_pcm = _read_wav_pcm(wav_path)
    assert (ch, sw, sr) == (2, 2, 48000)
    assert nframes == len(expected_pcm)
    assert np.array_equal(wav_pcm, expected_pcm)

    digest = hashlib.sha256(wav_path.read_bytes()).hexdigest()
    assert clip["sha256"] == digest
    assert sha_path.read_text(encoding="utf-8").strip() == f"{digest}  {wav_path.name}"

    sidecar = json.loads(json_path.read_text(encoding="utf-8"))
    assert sidecar == rec
    assert rec["note"] == "bright tone then quiet"
    assert "heard: a sound present" in rec["heard_states"]
    assert "heard: quiet, presence held" in rec["heard_states"]
    edge_kinds = [ed["edge"] for ed in rec["edges"]]
    assert "onset" in edge_kinds and "stop" in edge_kinds
    assert rec["presence_state"] == "presence_held"
    assert rec["presence_held"] is True
    assert len(rec["envelope_series"]) > 0
    for bad in ("felt", "skin", "ear_L", "ear_R"):
        assert bad not in json.dumps(rec["heard_states"])


def test_preroll_buffer_is_bounded_to_kept_sound_clip_s(tmp_path):
    assert ks.KEPT_SOUND_CLIP_S == 10.0
    total_hops = 230  # 11.5 s > 10.0 s (plus 4 waking hush hops)
    with Ears(seg(total_hops + 10, 0.3)) as e:
        e.step(total_hops)
        snap = e.path.pre_roll.snapshot()
        assert len(snap) == int(round(ks.KEPT_SOUND_CLIP_S / ks.HOP_SECONDS)) == 200
        res = ks.keep_sound(keep_dir=tmp_path)
    assert res["ok"] is True
    clip = res["kept"]["clip"]
    assert clip["frames"] == 200 * HOP48
    assert clip["duration_s"] == 10.0


def test_gap_inside_window_is_recorded_not_filled(tmp_path):
    with Ears(seg(40, 0.4)) as e:
        e.step(14)  # 4 hush + 10 audio hops
        before_frames = sum(len(a) for _, a in e.path.pre_roll.snapshot())
        e.adapter.hop_tee.publish_gap("READ_ERROR", "synthetic bus drop")
        e.step(10)  # 10 more audio hops
        after_frames = sum(len(a) for _, a in e.path.pre_roll.snapshot())
        res = ks.keep_sound(keep_dir=tmp_path)

    assert res["ok"] is True
    rec = res["kept"]
    read_errs = [g for g in rec["gaps"] if g["reason"] == "READ_ERROR"]
    assert len(read_errs) == 1
    assert read_errs[0]["after_frame"] == before_frames
    # WAV contains only real audio hops: no silence inserted for the gap.
    (_, _, _, nframes), _ = _read_wav_pcm(Path(rec["clip"]["path"]))
    assert nframes == after_frames
    assert after_frames - before_frames == 10 * HOP48


def test_nothing_written_without_keep_call(tmp_path):
    keep_dir = tmp_path / "kept_sounds"
    with Ears(seg(30, 0.4)) as e:
        e.step(25)
        assert len(e.path.pre_roll.snapshot()) > 0
    assert not keep_dir.exists()


def test_cap_refuses_without_deleting(tmp_path):
    assert ks.KEPT_SOUND_MAX_ITEMS == 50
    with Ears(seg(30, 0.4)) as e:
        e.step(15)
        r1 = ks.keep_sound(note="first", keep_dir=tmp_path, max_items=2)
        r2 = ks.keep_sound(note="second", keep_dir=tmp_path, max_items=2)
        r3 = ks.keep_sound(note="third", keep_dir=tmp_path, max_items=2)

    assert r1["ok"] is True and r2["ok"] is True
    assert r3["ok"] is False
    assert "cap reached" in r3["error"] and "nothing was deleted" in r3["error"]
    assert Path(r1["kept"]["clip"]["path"]).is_file()
    assert Path(r2["kept"]["clip"]["path"]).is_file()
    listed = ks.recall_sound(keep_dir=tmp_path)
    assert listed["count"] == 2
    assert {it["id"] for it in listed["items"]} == {r1["kept"]["id"], r2["kept"]["id"]}


def test_recall_sound_does_not_drain_live_queue_or_take_cues(tmp_path):
    frames = np.concatenate([seg(25, 0.0), seg(30, 0.5)])
    with Ears(frames) as e:
        cortex = try_create_cortex(mode="embedded")
        upd = cortex.process_coherent_input(
            {"sensations": [], "body_state": {}, "affective": {"valence": 0.0, "arousal": 0.1}},
            force=True,
        )
        e.step(18)  # quiet
        deliver_auditory_cues(experience_to_dict(upd))
        saved = ks.keep_sound(note="quiet room", keep_dir=tmp_path)
        assert saved["ok"] is True
        sid = saved["kept"]["id"]
        assert saved["kept"]["heard_line"] == "heard: quiet"

        # Now an onset happens and sits unread in the live mind queue.
        e.step(25)
        with e.path._mind_sub._sub.lock:
            pending_before = len(e.path._mind_sub._sub.queue)
        assert pending_before > 0

        listed = ks.recall_sound(keep_dir=tmp_path)
        detail = ks.recall_sound(sound_id=sid, keep_dir=tmp_path)
        with e.path._mind_sub._sub.lock:
            pending_after = len(e.path._mind_sub._sub.queue)

        assert pending_after == pending_before, "recall_sound drained live mind queue"
        assert listed["ok"] is True and listed["count"] == 1
        assert detail["ok"] is True
        # Past kept record keeps its own heard_line, never stamped with live onset.
        assert detail["sound"]["heard_line"] == "heard: quiet"
        assert detail["sound"]["clip"]["sample_rate"] == 48000
        assert detail["sound"]["clip"]["channels"] == 2
        assert detail["sound"]["clip"]["sha256"] == saved["kept"]["clip"]["sha256"]

        # Live HI feel still receives the pending onset cue.
        live = deliver_auditory_cues(experience_to_dict(upd))
        assert "auditory onset" in str(live.get("delta_from_last"))


def test_kept_sounds_survive_process_restart(tmp_path):
    with Ears(seg(25, 0.4)) as e:
        e.step(15)
        saved = ks.keep_sound(note="remember me", keep_dir=tmp_path)
    assert saved["ok"] is True
    sid = saved["kept"]["id"]

    env = dict(os.environ)
    env[ks.ENV_KEPT_SOUNDS_DIR] = str(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "EmbodI" / "ReflexKernel" / "src"), str(ROOT)])
    code = (
        "import json; from reflexkernel.perception.kept_sounds import recall_sound; "
        f"print(json.dumps(recall_sound(sound_id={sid!r})))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["sound"]["id"] == sid
    assert out["sound"]["note"] == "remember me"
    assert out["sound"]["clip"]["sha256"] == saved["kept"]["clip"]["sha256"]


def test_tools_in_registry_schemas_and_saddle_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv(ks.ENV_KEPT_SOUNDS_DIR, str(tmp_path))

    import types

    fake_chat = types.SimpleNamespace(tool=lambda **kw: kw)
    fake_sdk = types.SimpleNamespace(chat=fake_chat)
    monkeypatch.setitem(sys.modules, "xai_sdk", fake_sdk)
    monkeypatch.setitem(sys.modules, "xai_sdk.chat", fake_chat)
    schemas = {t["name"]: t for t in build_xai_tools()}
    assert "keep_sound" in schemas and "recall_sound" in schemas
    assert "own choice" in schemas["keep_sound"]["description"].lower()

    # Embedded backend via ToolRegistry
    be = EmbeddedBodyBackend.__new__(EmbeddedBodyBackend)
    reg = ToolRegistry(be, HIAgentConfig())
    with Ears(seg(25, 0.4)) as e:
        e.step(15)
        k_out = json.loads(reg.dispatch("keep_sound", {"note": "via registry"}))
        assert k_out["ok"] is True
        sid = k_out["kept"]["id"]
        r_out = json.loads(reg.dispatch("recall_sound", {"sound_id": sid}))
        assert r_out["ok"] is True
        assert r_out["sound"]["note"] == "via registry"

        # Saddle HTTP endpoints
        fastapi = pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient
        from reflexkernel.interface import server as srv

        kernel = ReflexKernel(load_config())
        kernel.cfg.interface.server.enable_rate_limit = False
        app = srv.create_app(kernel, kernel.cfg.interface.server)
        headers = {"X-API-Key": kernel.cfg.interface.server.api_key}
        with TestClient(app) as client:
            pk = client.post("/api/v1/auditory/keep", json={"note": "via saddle"}, headers=headers).json()
            assert pk["ok"] is True
            sid2 = pk["kept"]["id"]
            gl = client.get("/api/v1/auditory/kept", headers=headers).json()
            assert gl["ok"] is True and gl["count"] == 2
            gd = client.get("/api/v1/auditory/kept", params={"sound_id": sid2}, headers=headers).json()
            assert gd["ok"] is True and gd["sound"]["note"] == "via saddle"
