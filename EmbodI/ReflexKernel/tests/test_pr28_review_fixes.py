"""Review fixes for cue delivery and kept sounds. Offline only."""
from __future__ import annotations

import os
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception import kept_sounds as ks
from reflexkernel.perception.live_auditory_path import LiveAuditoryPath
from SensoryCortex import heard
from SensoryCortex.integration import deliver_auditory_cues, experience_to_dict, reset_auditory_recall, try_create_cortex
from HIAgent.body.embedded import EmbeddedBodyBackend

SR = 48000


def frames(parts):
    out = []
    for hops, amp in parts:
        t = np.arange(hops * 2400) / SR
        a = np.full_like(t, 1e-6) if amp == 0 else amp * np.sin(2 * np.pi * 440 * t + 0.2)
        x = ics.pack_s32_24in32(a) | (1 << 8)
        out.append(np.stack([x, x], axis=1))
    return np.concatenate(out)


@pytest.fixture
def ears():
    reset_auditory_recall()
    heard.reset_heard_state()
    path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(frames([(30, 0.0), (60, 0.5)])))
    assert path.start().state == "listening"
    path._stop.set()
    path._thread.join(timeout=5)
    try:
        yield path
    finally:
        path.stop()
        heard.reset_heard_state()


def step(path, n):
    for _ in range(n):
        path.adapter.step()


@pytest.mark.parametrize("force", [False, True])
def test_embedded_feel_without_experience_leaves_cue_for_next_read(ears, monkeypatch, force):
    import SensoryCortex.adapters as adapters

    cortex = try_create_cortex(mode="embedded")
    update = cortex.process_coherent_input(
        {"sensations": [], "body_state": {}, "affective": {"valence": 0.0, "arousal": 0.1}},
        force=True,
    )
    step(ears, 18)
    deliver_auditory_cues(experience_to_dict(update))
    step(ears, 20)
    experience_to_dict(update)  # background read observes the onset

    monkeypatch.setattr(adapters, "drive_shared_sim", lambda *a, **k: {})
    body = EmbeddedBodyBackend.__new__(EmbeddedBodyBackend)
    body._require = lambda: None
    body._api = SimpleNamespace(get_state=lambda: {'tick': 0})
    body._kernel = None
    body._sim = None
    body._cortex = SimpleNamespace(
        process_coherent_input=lambda *a, **k: None,
        get_current_experience=lambda: None,
    )
    empty = body.feel(force=force)
    assert empty["ok"] is True
    assert empty["experience"] is None

    live = deliver_auditory_cues(experience_to_dict(update))
    assert str(live.get("delta_from_last")).count("auditory onset") == 1
    again = deliver_auditory_cues(experience_to_dict(update))
    assert "auditory onset" not in str(again.get("delta_from_last"))


def test_keep_sound_refuses_when_ears_are_absent(tmp_path):
    path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(frames([(4, 0.5)]), fail_open=True))
    assert path.start().state == "absent"
    try:
        target = tmp_path / "kept"
        res = ks.keep_sound(note="nothing heard", keep_dir=target)
    finally:
        path.stop()
    assert res["ok"] is False
    assert not target.exists()


def test_keep_sound_refuses_empty_preroll_or_ears_no_longer_listening(ears, tmp_path):
    target = tmp_path / "kept"
    assert ks.keep_sound(keep_dir=target)["ok"] is False
    step(ears, 15)
    # Capture later stopped: buffered audio exists, but the ears are not listening.
    ears.status = type(ears.status)("absent", "live stereo capture stopped")
    res = ks.keep_sound(keep_dir=target)
    assert res["ok"] is False
    assert not target.exists()


def _fail_sidecar(monkeypatch, mode):
    """Fail while creating or publishing the JSON sidecar."""
    real_replace = os.replace
    real_write = Path.write_text

    def replace(src, dst):
        if str(dst).endswith(".json") and mode == "json":
            raise OSError("simulated disk failure")
        return real_replace(src, dst)

    def write_text(self, *a, **k):
        if self.name.endswith(".json") and mode == "json":
            raise OSError("simulated disk failure")
        return real_write(self, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "write_text", write_text)


def test_write_failure_returns_error_and_removes_partial_files(ears, tmp_path, monkeypatch):
    step(ears, 15)
    first = ks.keep_sound(note="earlier", keep_dir=tmp_path)
    assert first["ok"] is True
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    _fail_sidecar(monkeypatch, "json")
    res = ks.keep_sound(note="fails", keep_dir=tmp_path)
    assert res["ok"] is False
    assert "simulated disk failure" in res["error"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_saddle_keep_write_failure_is_not_500(ears, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from reflexkernel.config import load_config
    from reflexkernel.interface import server as srv
    from reflexkernel.kernel import ReflexKernel

    monkeypatch.setenv(ks.ENV_KEPT_SOUNDS_DIR, str(tmp_path))
    step(ears, 15)
    kernel = ReflexKernel(load_config())
    kernel.cfg.interface.server.enable_rate_limit = False
    app = srv.create_app(kernel, kernel.cfg.interface.server)
    headers = {"X-API-Key": kernel.cfg.interface.server.api_key}
    _fail_sidecar(monkeypatch, "json")
    with TestClient(app) as client:
        resp = client.post("/api/v1/auditory/keep", json={}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert list(tmp_path.iterdir()) == []


def test_kept_sound_files_are_published_with_atomic_replace(ears, tmp_path, monkeypatch):
    step(ears, 15)
    real_replace = os.replace
    published = []

    def replace(src, dst):
        src, dst = Path(src), Path(dst)
        assert src.parent == dst.parent
        assert src.stat().st_size > 0
        published.append(dst.name)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    res = ks.keep_sound(keep_dir=tmp_path)
    assert res["ok"] is True
    wav = Path(res["kept"]["clip"]["path"])
    assert published == [wav.name, wav.name + ".sha256", wav.with_suffix(".json").name]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(published)


def test_concurrent_keeps_cannot_exceed_cap(ears, tmp_path, monkeypatch):
    step(ears, 15)
    assert ks.keep_sound(note="initial", keep_dir=tmp_path, max_items=2)["ok"] is True

    real_list = ks._list_sidecars
    first_checked = threading.Event()
    second_checked = threading.Event()
    second_done_or_waiting = threading.Event()
    lock = getattr(ks, "_KEEP_LOCK", None)

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread().name == "second":
                second_done_or_waiting.set()
            return lock.__enter__()

        def __exit__(self, *a):
            return lock.__exit__(*a)

    if lock is not None:
        monkeypatch.setattr(ks, "_KEEP_LOCK", ObservedLock())

    def listing(d):
        result = real_list(d)
        name = threading.current_thread().name
        if name == "first" and not first_checked.is_set():
            first_checked.set()
            assert second_done_or_waiting.wait(timeout=10)
            if second_checked.is_set():
                assert second_finished.wait(timeout=10)
        elif name == "second":
            second_checked.set()
            second_done_or_waiting.set()
        return result

    second_finished = threading.Event()
    monkeypatch.setattr(ks, "_list_sidecars", listing)
    results = {}

    def run(name):
        try:
            results[name] = ks.keep_sound(note=name, keep_dir=tmp_path, max_items=2)
        finally:
            if name == "second":
                second_finished.set()
                second_done_or_waiting.set()

    a = threading.Thread(target=run, args=("first",), name="first")
    b = threading.Thread(target=run, args=("second",), name="second")
    a.start()
    assert first_checked.wait(timeout=10)
    b.start()
    a.join(timeout=15)
    b.join(timeout=15)
    assert not a.is_alive() and not b.is_alive()
    assert sorted([results["first"]["ok"], results["second"]["ok"]]) == [False, True]
    assert len(list(tmp_path.glob("*.json"))) == 2
    assert len(list(tmp_path.glob("*.wav"))) == 2


def test_clip_is_in_hop_order_and_sidecar_records_mismatches(ears, tmp_path, monkeypatch):
    step(ears, 15)
    hop_a, hop_b, hop_c, hop_d = [idx for idx, _ in ears.pre_roll.snapshot()][-4:]
    stream = list(ears.hop_tee.snapshot_stream_a())
    audio_hops = dict(ears.pre_roll.snapshot())

    # hop_b: audio with no Stream A record. hop_c: Stream A record with no audio yet.
    fake_stream = [r for r in stream if int(r.header.hop_index) != hop_b]
    missing_audio = [(i, a) for i, a in ears.pre_roll.snapshot() if i != hop_c]
    monkeypatch.setattr(ears.hop_tee, "snapshot_stream_a", lambda: fake_stream)
    monkeypatch.setattr(ears.pre_roll, "snapshot", lambda: list(reversed(missing_audio)))

    res = ks.keep_sound(keep_dir=tmp_path)
    assert res["ok"] is True
    rec = res["kept"]
    with wave.open(rec["clip"]["path"], "rb") as wf:
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").reshape(-1, 2)
    expected = np.concatenate([audio_hops[i] for i in sorted(i for i, _ in missing_audio)])
    assert np.array_equal(pcm, expected)

    assert [h["hop_index"] for h in rec["unmatched_hops"]] == [hop_b]
    assert [h["hop_index"] for h in rec["hops_without_audio"]] == [hop_c]
    window = sorted(
        {int(r.header.hop_index) for r in fake_stream if int(r.header.hop_index) >= min(i for i, _ in missing_audio)}
        | {i for i, _ in missing_audio}
    )
    assert rec["envelope_hop_indices"] == window
    assert len(rec["envelope_series"]) == len(window)
    assert rec["envelope_series"][window.index(hop_b)] is None
    assert hop_a in window and hop_d in window


def test_id_collision_does_not_overwrite_existing_files(ears, tmp_path, monkeypatch):
    step(ears, 15)
    monkeypatch.setattr(ks.uuid, "uuid4", lambda: SimpleNamespace(hex="deadbeef" * 4))
    first = ks.keep_sound(note="original", keep_dir=tmp_path)
    assert first["ok"] is True
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    # Force the same timestamp and id again.
    fixed = ks.datetime

    class FixedDatetime(fixed):
        @classmethod
        def now(cls, tz=None):
            from datetime import datetime
            stem = next(tmp_path.glob("*.wav")).stem
            return datetime.strptime(stem.split("_")[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=tz)

    monkeypatch.setattr(ks, "datetime", FixedDatetime)
    second = ks.keep_sound(note="collision", keep_dir=tmp_path)
    assert second["ok"] is False
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
