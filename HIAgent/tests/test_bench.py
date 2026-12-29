"""Offline tests for the direct LAN bench (recorder, summarizer, server, CLI)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from HIAgent.bench.recorder import BenchSessionRecorder  # noqa: E402
from HIAgent.bench.server import (  # noqa: E402
    SaddleReader,
    TelemetryPoller,
    build_snapshot,
    create_bench_app,
)
from HIAgent.bench.summarize import channel_summaries, load_records, main as summarize_main, render_markdown  # noqa: E402


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _seat(name: str, ch: int, intensity: Optional[float], *, delivered: bool, lingering: bool = False, **extra: Any) -> Dict[str, Any]:
    d = {
        "seat": name,
        "channel": ch,
        "in_sensations": delivered,
        "in_feel": delivered,
        "lingering": lingering,
        "intensity": intensity,
    }
    d.update(extra)
    return d


def _snap(seats: List[Dict[str, Any]], ts: str = "2026-12-21T04:00:00+00:00", reachable: bool = True) -> Dict[str, Any]:
    return {"ts": ts, "saddle_reachable": reachable, "seats": seats, "feel": {"feel_line": "feel: test", "source": "sensory_cortex"}}


QUIET = [_seat("torso_front", 0, None, delivered=False), _seat("torso_upper_right_chest", 3, None, delivered=False)]


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------
def test_recorder_file_name_and_session_events(tmp_path):
    rec = BenchSessionRecorder(tmp_path)
    rec.session_start(backend="saddle", model="m")
    rec.close()
    assert rec.path.name.startswith("bench_") and rec.path.name.endswith("Z.jsonl")
    rows = _read_jsonl(rec.path)
    assert [r["t"] for r in rows] == ["session_start", "session_end"]
    for r in rows:
        assert r["ts"].endswith("+00:00")
    assert rows[0]["backend"] == "saddle"


def test_recorder_logs_state_change_and_dedups_small_drift(tmp_path):
    rec = BenchSessionRecorder(tmp_path, heartbeat_sec=100.0)
    assert rec.observe_signal(_snap(QUIET), now_mono=0.0) == "start"
    # tiny drift below the 0.02 log-dedup delta: not logged
    assert rec.observe_signal(_snap(QUIET), now_mono=0.2) is None
    pressed = [_seat("torso_front", 0, 0.70, delivered=True), QUIET[1]]
    assert rec.observe_signal(_snap(pressed), now_mono=0.4) == "change"
    drift = [_seat("torso_front", 0, 0.71, delivered=True), QUIET[1]]
    assert rec.observe_signal(_snap(drift), now_mono=0.6) is None
    bigger = [_seat("torso_front", 0, 0.725, delivered=True), QUIET[1]]
    assert rec.observe_signal(_snap(bigger), now_mono=0.8) == "change"
    assert rec.observe_signal(_snap(QUIET), now_mono=1.0) == "change"
    rec.close()
    rows = [r for r in _read_jsonl(rec.path) if r["t"] == "signal_sample"]
    assert [r["reason"] for r in rows] == ["start", "change", "change", "change"]
    assert rows[1]["changed"] == ["torso_front"]
    assert rows[1]["seats"][0]["intensity"] == 0.70
    assert rows[1]["feel"]["feel_line"] == "feel: test"


def test_recorder_slow_drift_accumulates_against_last_logged(tmp_path):
    rec = BenchSessionRecorder(tmp_path, heartbeat_sec=100.0)
    rec.observe_signal(_snap([_seat("torso_front", 0, 0.10, delivered=True)]), now_mono=0.0)
    assert rec.observe_signal(_snap([_seat("torso_front", 0, 0.111, delivered=True)]), now_mono=0.2) is None
    assert rec.observe_signal(_snap([_seat("torso_front", 0, 0.121, delivered=True)]), now_mono=0.4) == "change"
    rec.close()


def test_recorder_lingering_and_clipped_flips_are_changes(tmp_path):
    rec = BenchSessionRecorder(tmp_path, heartbeat_sec=100.0)
    rec.observe_signal(_snap([_seat("torso_front", 0, 0.70, delivered=True)]), now_mono=0.0)
    assert rec.observe_signal(_snap([_seat("torso_front", 0, 0.70, delivered=True, lingering=True)]), now_mono=0.2) == "change"
    assert rec.observe_signal(_snap([_seat("torso_front", 0, 0.70, delivered=True, lingering=True, clipped=True)]), now_mono=0.4) == "change"
    rec.close()


def test_recorder_idle_heartbeat(tmp_path):
    rec = BenchSessionRecorder(tmp_path, heartbeat_sec=5.0)
    assert rec.observe_signal(_snap(QUIET), now_mono=0.0) == "start"
    assert rec.observe_signal(_snap(QUIET), now_mono=4.9) is None
    assert rec.observe_signal(_snap(QUIET), now_mono=5.0) == "heartbeat"
    assert rec.observe_signal(_snap(QUIET), now_mono=9.0) is None
    assert rec.observe_signal(_snap(QUIET), now_mono=10.1) == "heartbeat"
    rec.close()
    rows = [r for r in _read_jsonl(rec.path) if r["t"] == "signal_sample"]
    assert [r["reason"] for r in rows] == ["start", "heartbeat", "heartbeat"]


def test_recorder_saddle_unreachable_logged_once_per_edge(tmp_path):
    rec = BenchSessionRecorder(tmp_path, heartbeat_sec=5.0)
    down = _snap([], reachable=False)
    down["saddle_error"] = "conn refused"
    assert rec.observe_signal(down, now_mono=0.0) == "saddle_unreachable"
    assert rec.observe_signal(down, now_mono=1.0) is None
    assert rec.observe_signal(_snap(QUIET), now_mono=2.0) == "change"
    rec.close()


def test_recorder_mind_turn_and_marker_schema(tmp_path):
    rec = BenchSessionRecorder(tmp_path)
    snap = _snap([_seat("torso_upper_left_chest", 2, 0.72, delivered=True)])
    rec.mind_turn(
        user="what do you feel?",
        reply="pressure on my left side",
        latency_ms=1234.56,
        feel_payloads=[{"via": "backend.feel", "force": False, "result": {"ok": True}}],
        tool_calls=[{"name": "feel", "args": {}, "result": {"feel_line": "feel: x"}}],
        snapshot=snap,
    )
    out = rec.bench_marker(label="A2", note="firm press A2 — noticed?", snapshot=snap)
    rec.close()
    rows = _read_jsonl(rec.path)
    turn = next(r for r in rows if r["t"] == "mind_turn")
    assert turn["user"] == "what do you feel?"
    assert turn["reply"] == "pressure on my left side"
    assert turn["latency_ms"] == 1234.6
    assert turn["feel_payloads"][0]["result"] == {"ok": True}
    assert turn["tool_calls"][0]["name"] == "feel"
    assert turn["snapshot_before"]["seats"][0]["seat"] == "torso_upper_left_chest"
    marker = next(r for r in rows if r["t"] == "bench_marker")
    assert marker["label"] == "A2"
    assert marker["note"] == "firm press A2 — noticed?"
    assert marker["snapshot"]["seats"][0]["intensity"] == 0.72
    assert out["ts"] == marker["ts"]


def test_recorder_writes_do_not_block_caller(tmp_path):
    rec = BenchSessionRecorder(tmp_path)
    t0 = time.perf_counter()
    for i in range(500):
        rec.mind_turn(user=str(i), reply="r", latency_ms=1.0)
    elapsed = time.perf_counter() - t0
    rec.close()
    assert elapsed < 1.0
    assert sum(1 for r in _read_jsonl(rec.path) if r["t"] == "mind_turn") == 500


def test_recorder_thread_safe_concurrent_writers(tmp_path):
    rec = BenchSessionRecorder(tmp_path)

    def worker(n: int) -> None:
        for i in range(100):
            rec.bench_marker(label=str(n), note=str(i))

    ts = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    rec.close()
    assert sum(1 for r in _read_jsonl(rec.path) if r["t"] == "bench_marker") == 400


# ---------------------------------------------------------------------------
# Snapshot building from real Saddle shapes
# ---------------------------------------------------------------------------
def test_build_snapshot_maps_saddle_shapes():
    sens = {
        "sensations": [
            {"zone": "torso_front", "intensity": 0.709, "source_features": ["fsr.0"], "temporal_quality": "sustained", "description": "Pressure at the sternum (0.71)."},
            {"zone": "torso_upper_right_chest", "intensity": 0.70, "source_features": ["fsr.3"], "temporal_quality": "lingering", "description": "Afterglow"},
            {"zone": "whole_body", "intensity": 0.04, "source_features": ["contact_intensity"], "category": "other"},
        ]
    }
    exp = {
        "source": "sensory_cortex",
        "experience": {
            "salient_sensations": [{"zone": "torso_front", "intensity": 0.709, "temporal_quality": "sustained"}],
            "activation_pattern": {"source_path": "physical", "zones": {"torso_front": 0.709}, "meta": {"feel_line": "feel: torso_front=0.71"}},
            "affective_core": {"overall_mood": "calm_receptive"},
        },
    }
    snap = build_snapshot(sens, exp)
    seats = {s["seat"]: s for s in snap["seats"]}
    assert set(seats) == {"torso_front", "torso_lower_front", "torso_upper_left_chest", "torso_upper_right_chest"}
    assert seats["torso_front"]["in_sensations"] and seats["torso_front"]["in_feel"]
    assert seats["torso_front"]["channel"] == 0
    assert seats["torso_front"]["feel_zone"] == 0.709
    assert seats["torso_upper_right_chest"]["lingering"] is True
    assert seats["torso_upper_left_chest"]["in_sensations"] is False
    assert seats["torso_upper_left_chest"]["intensity"] is None
    assert [o["zone"] for o in snap["other_sensations"]] == ["whole_body"]
    assert snap["feel"]["feel_line"] == "feel: torso_front=0.71"
    assert [s["channel"] for s in snap["seats"]] == [0, 1, 2, 3]


def test_build_snapshot_adds_future_channel_dynamically():
    sens = {"sensations": [{"zone": "ear_L", "intensity": 0.3, "source_features": ["fsr.4"]}]}
    snap = build_snapshot(sens, {})
    assert any(s["seat"] == "ear_L" and s["channel"] == 4 for s in snap["seats"])


def test_saddle_reader_is_get_only():
    assert not hasattr(SaddleReader, "post")
    import inspect
    from HIAgent.bench import server

    src = inspect.getsource(server)
    assert 'method="GET"' in src
    assert 'method="POST"' not in src


# ---------------------------------------------------------------------------
# Summarizer
# ---------------------------------------------------------------------------
def _write_session(path: Path) -> None:
    rows = [
        {"t": "session_start", "ts": "2026-12-21T04:00:00+00:00", "backend": "saddle", "model": "grok-x", "saddle_url": "http://127.0.0.1:8000", "poll_hz": 4.5},
        {"t": "signal_sample", "ts": "2026-12-21T04:00:00+00:00", "reason": "start", "seats": [
            _seat("torso_front", 0, None, delivered=False),
            _seat("torso_upper_right_chest", 3, 0.15, delivered=True),
        ]},
        {"t": "signal_sample", "ts": "2026-12-21T04:00:02+00:00", "reason": "change", "changed": ["torso_front"], "seats": [
            _seat("torso_front", 0, 0.69, delivered=True, raw_counts=22612),
            _seat("torso_upper_right_chest", 3, 0.15, delivered=True),
        ]},
        {"t": "bench_marker", "ts": "2026-12-21T04:00:03+00:00", "label": "", "note": "firm press A0 — noticed?", "snapshot": {"seats": [_seat("torso_front", 0, 0.69, delivered=True)], "feel": {"feel_line": "feel: torso_front=0.69"}}},
        {"t": "signal_sample", "ts": "2026-12-21T04:00:04+00:00", "reason": "change", "seats": [
            _seat("torso_front", 0, 0.70, delivered=True, raw_counts=22810, clipped=True),
            _seat("torso_upper_right_chest", 3, 0.16, delivered=True),
        ]},
        {"t": "mind_turn", "ts": "2026-12-21T04:00:05+00:00", "user": "Do you feel anything?", "reply": "Yes, a press at my sternum.", "latency_ms": 1830.0,
         "feel_payloads": [{"via": "backend.feel", "result": {"experience": {"salient_sensations": [{"zone": "torso_front", "intensity": 0.7}]}}}],
         "tool_calls": [], "snapshot_before": {"seats": [_seat("torso_front", 0, 0.70, delivered=True)]}},
        {"t": "signal_sample", "ts": "2026-12-21T04:00:06+00:00", "reason": "change", "seats": [
            _seat("torso_front", 0, 0.65, delivered=True, lingering=True),
            _seat("torso_upper_right_chest", 3, 0.16, delivered=True),
        ]},
        {"t": "session_end", "ts": "2026-12-21T04:01:30+00:00"},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_summarize_markdown(tmp_path):
    log = tmp_path / "bench_20261221T040000Z.jsonl"
    _write_session(log)
    md = render_markdown(load_records(log), source=str(log))
    assert "# Embodi bench session digest" in md
    assert "Duration: 1:30" in md
    assert "model: grok-x" in md
    assert "| torso_front | A0 |" in md
    assert "delivered in every sample (check resting preload)" in md
    assert "clipped" in md
    assert "**torso_front** press intervals" in md
    assert "22810" in md
    assert "firm press A0 — noticed?" in md
    assert "Do you feel anything?" in md
    assert "feel() delivered: torso_front" in md
    assert "Yes, a press at my sternum." in md
    assert "1830 ms" in md
    # marker comes before the turn chronologically
    assert md.index("firm press A0") < md.index("Do you feel anything?")


def test_channel_summary_intervals_and_preload():
    log_rows = []
    p = Path("/nonexistent")
    del p, log_rows
    samples = [
        {"ts": "t0", "seats": [_seat("a", 0, None, delivered=False), _seat("b", 1, 0.2, delivered=True)]},
        {"ts": "t1", "seats": [_seat("a", 0, 0.5, delivered=True), _seat("b", 1, 0.2, delivered=True)]},
        {"ts": "t2", "seats": [_seat("a", 0, None, delivered=False), _seat("b", 1, 0.2, delivered=True)]},
        {"ts": "t3", "seats": [_seat("a", 0, 0.6, delivered=True), _seat("b", 1, 0.2, delivered=True)]},
    ]
    cs = {c["seat"]: c for c in channel_summaries(samples)}
    assert len(cs["a"]["intervals"]) == 2
    assert cs["a"]["intervals"][0]["released_by"] == "t2"
    assert cs["a"]["baseline_never_quiet"] is False
    assert cs["b"]["baseline_never_quiet"] is True
    assert cs["a"]["peak_intensity"] == 0.6


def test_summarize_cli_writes_out(tmp_path, capsys):
    log = tmp_path / "bench_x.jsonl"
    _write_session(log)
    out = tmp_path / "digest.md"
    assert summarize_main([str(log), "--out", str(out)]) == 0
    assert "Embodi bench session digest" in out.read_text(encoding="utf-8")
    assert summarize_main([str(tmp_path / "missing.jsonl")]) == 1


# ---------------------------------------------------------------------------
# Server (fake Saddle + fake mind)
# ---------------------------------------------------------------------------
class FakeReader:
    base_url = "http://fake-saddle:8000"

    def __init__(self):
        self.calls: List[str] = []
        self.pressed = True

    snapshot = False  # legacy Saddle by default: afferent snapshot -> 404

    def get(self, path: str, query: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        self.calls.append(path)
        if path == "/api/v1/afferent/snapshot":
            import urllib.error

            raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        if path == "/health":
            return {"status": "ok"}
        if path == "/api/v1/sensations":
            sens = []
            if self.pressed:
                sens.append({"zone": "torso_upper_left_chest", "intensity": 0.72, "source_features": ["fsr.2"], "temporal_quality": "sustained", "description": "Pressure at the upper-left chest (0.72)."})
            return {"detail_level": "normal", "sensations": sens, "state_summary": {}}
        if path == "/api/v1/experience":
            assert query == {"force": "false"}
            sal = [{"zone": "torso_upper_left_chest", "intensity": 0.72}] if self.pressed else []
            return {"ok": True, "source": "sensory_cortex", "experience": {"salient_sensations": sal, "activation_pattern": {"zones": {"torso_upper_left_chest": 0.72 if self.pressed else 0.0}, "meta": {"feel_line": "feel: torso_upper_left_chest=0.72"}}}}
        raise AssertionError(path)

    def reachable(self):
        return True, None


class FakeBackend:
    name = "fake"

    def feel(self, force: bool = False) -> Dict[str, Any]:
        return {"ok": True, "force": force, "experience": {"salient_sensations": [{"zone": "torso_upper_left_chest", "intensity": 0.72}]}}


class FakeRegistry:
    def __init__(self, backend: FakeBackend):
        self.backend = backend

    def dispatch(self, name: str, arguments: Any = None) -> str:
        return json.dumps({"ok": True, "feel_line": "feel: torso_upper_left_chest=0.72"})


class FakeAgent:
    def __init__(self):
        self._started = True
        self.backend = FakeBackend()
        self.registry = FakeRegistry(self.backend)
        self.config = type("C", (), {"backend": "saddle", "model": "fake-model"})()
        self.turns: List[str] = []

    def turn(self, text: str) -> str:
        self.turns.append(text)
        self.backend.feel(force=False)  # auto-prepend feel
        self.registry.dispatch("feel", {"force": True})
        time.sleep(0.01)
        return f"heard: {text}; upper-left chest pressure"


@pytest.fixture
def bench(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    reader = FakeReader()
    agent = FakeAgent()
    rec = BenchSessionRecorder(tmp_path)
    rec.session_start(backend="saddle")
    app = create_bench_app(agent, saddle_url=reader.base_url, recorder=rec, reader=reader, start_poller=False)
    app.state.poller.sample_once()
    with TestClient(app) as client:
        yield client, app, agent, rec, reader
    rec.close()


def test_index_serves_ui(bench):
    client, *_ = bench
    r = client.get("/")
    assert r.status_code == 200
    assert "Embodi LAN Bench" in r.text
    assert "/bench/stream" in r.text and "/bench/chat" in r.text and "/bench/marker" in r.text


def test_health(bench):
    client, _, _, rec, _ = bench
    j = client.get("/bench/health").json()
    assert j["ok"] is True
    assert j["auth_required"] is False
    assert j["saddle_reachable"] is True
    assert j["log_path"] == str(rec.path)
    assert j["model"] == "fake-model"


def test_telemetry_read_only_snapshot(bench):
    client, _, _, _, reader = bench
    j = client.get("/bench/telemetry").json()
    seats = {s["seat"]: s for s in j["seats"]}
    assert seats["torso_upper_left_chest"]["in_sensations"] is True
    assert seats["torso_front"]["in_sensations"] is False
    assert j["feel"]["feel_line"] == "feel: torso_upper_left_chest=0.72"
    assert set(reader.calls) <= {"/health", "/api/v1/sensations", "/api/v1/experience", "/api/v1/afferent/snapshot"}


SSE_TEST_BOUND_S = 30  # hard bound: no streaming test may hang the suite


@contextlib.contextmanager
def sse_time_bound(name: str, seconds: float = SSE_TEST_BOUND_S):
    """Fail the test after `seconds` instead of hanging (SIGALRM, main thread, Unix)."""
    use_alarm = hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()

    def _expired(signum, frame):
        raise TimeoutError(f"{name} exceeded {seconds}s")

    prev = None
    if use_alarm:
        prev = signal.signal(signal.SIGALRM, _expired)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, prev)


def read_sse_until(app, path: str, done) -> Dict[str, Any]:
    """Open an SSE response straight through the ASGI interface and read until `done(text)`.

    Starlette 1.3.x TestClient buffers the whole response before returning, so
    `client.stream()` on an endless SSE stream never returns there (it hangs before
    the headers). Driving the app directly returns as soon as the first chunks arrive
    on every Starlette version. The response task is cancelled once `done` is true.
    Returns {"status", "headers", "body"}.
    """

    async def _run() -> Dict[str, Any]:
        status: Dict[str, Any] = {}
        chunks: List[bytes] = []
        finished = asyncio.Event()
        disconnected = asyncio.Event()

        async def receive():
            if not status.get("requested"):
                status["requested"] = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                status["status"] = message["status"]
                status["headers"] = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
            elif message["type"] == "http.response.body":
                chunks.append(bytes(message.get("body", b"")))
                if done(b"".join(chunks).decode("utf-8", "replace")):
                    finished.set()
                if not message.get("more_body", False):
                    finished.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }
        task = asyncio.ensure_future(app(scope, receive, send))
        waiter = asyncio.ensure_future(finished.wait())
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if not task.done():
            disconnected.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        elif task.exception() is not None:
            raise task.exception()
        return {
            "status": status.get("status"),
            "headers": status.get("headers", {}),
            "body": b"".join(chunks).decode("utf-8", "replace"),
        }

    return asyncio.run(_run())


def _sse_frame_complete(buf: str) -> bool:
    return "data: " in buf and "\n\n" in buf.split("data: ", 1)[1]

def test_stream_sse_framing(bench):
    _client, app, *_ = bench
    with sse_time_bound("test_stream_sse_framing"):
        res = read_sse_until(app, "/bench/stream", _sse_frame_complete)
    assert res["status"] == 200
    assert res["headers"]["content-type"].startswith("text/event-stream")
    buf = res["body"]
    assert "event: telemetry" in buf
    data_line = next(line for line in buf.splitlines() if line.startswith("data: "))
    payload = json.loads(data_line[len("data: "):])
    assert "seats" in payload and payload["saddle_reachable"] is True


def test_chat_records_mind_turn(bench):
    client, _, agent, rec, _ = bench
    r = client.post("/bench/chat", json={"message": "Do you feel my hand?"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True
    assert j["reply"] == "heard: Do you feel my hand?; upper-left chest pressure"
    assert j["latency_ms"] >= 10.0
    assert j["feel_payloads"][0]["result"]["experience"]["salient_sensations"][0]["zone"] == "torso_upper_left_chest"
    assert j["tool_calls"][0]["name"] == "feel"
    assert agent.turns == ["Do you feel my hand?"]
    # wrappers restored
    assert "feel" not in agent.backend.__dict__
    assert "dispatch" not in agent.registry.__dict__
    rec.flush()
    rows = _read_jsonl(rec.path)
    turn = next(x for x in rows if x["t"] == "mind_turn")
    assert turn["user"] == "Do you feel my hand?"
    assert turn["tool_calls"][0]["result"]["feel_line"].startswith("feel:")
    assert turn["snapshot_before"]["seats"]


def test_chat_rejects_empty_and_unstarted(bench):
    client, _, agent, _, _ = bench
    assert client.post("/bench/chat", json={"message": "  "}).status_code == 400
    agent._started = False
    assert client.post("/bench/chat", json={"message": "hi"}).status_code == 503


def test_chat_records_error(bench):
    client, _, agent, rec, _ = bench

    def boom(text: str) -> str:
        raise RuntimeError("llm down")

    agent.turn = boom
    j = client.post("/bench/chat", json={"message": "hi"}).json()
    assert j["ok"] is False and "llm down" in j["error"]
    rec.flush()
    turn = next(x for x in _read_jsonl(rec.path) if x["t"] == "mind_turn")
    assert turn["error"] == "llm down"


def test_marker_records_concurrent_snapshot(bench):
    client, _, agent, rec, _ = bench
    r = client.post("/bench/marker", json={"note": "firm press A2 — noticed?"})
    assert r.status_code == 200
    j = r.json()
    assert j["recorded"] is True
    assert agent.turns == []  # marker never touches the mind
    rec.flush()
    m = next(x for x in _read_jsonl(rec.path) if x["t"] == "bench_marker")
    assert m["note"] == "firm press A2 — noticed?"
    seats = {s["seat"]: s for s in m["snapshot"]["seats"]}
    assert seats["torso_upper_left_chest"]["intensity"] == 0.72
    assert client.post("/bench/marker", json={}).status_code == 400


def test_poller_logs_signal_samples(tmp_path):
    reader = FakeReader()
    rec = BenchSessionRecorder(tmp_path)
    poller = TelemetryPoller(reader, rec, poll_hz=4.5)
    s1 = poller.sample_once()
    assert s1["log_reason"] == "start"
    s2 = poller.sample_once()
    assert s2["log_reason"] is None
    reader.pressed = False
    s3 = poller.sample_once()
    assert s3["log_reason"] == "change"
    assert s3["seq"] == 3
    rec.close()
    rows = [x for x in _read_jsonl(rec.path) if x["t"] == "signal_sample"]
    assert len(rows) == 2


@pytest.fixture
def token_bench(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    monkeypatch.setenv("EMBODI_BENCH_TOKEN", "secret-bench")
    from HIAgent.bench.server import token_from_env

    reader = FakeReader()
    rec = BenchSessionRecorder(tmp_path)
    app = create_bench_app(FakeAgent(), saddle_url=reader.base_url, recorder=rec, reader=reader, token=token_from_env(), start_poller=False)
    app.state.poller.sample_once()
    with TestClient(app) as client:
        yield client
    rec.close()


def test_token_enforced(token_bench):
    c = token_bench
    assert c.get("/").status_code == 200
    h = c.get("/bench/health").json()
    assert h["auth_required"] is True
    assert c.get("/bench/telemetry").status_code == 401
    assert c.get("/bench/telemetry", headers={"X-Bench-Token": "wrong"}).status_code == 401
    assert c.get("/bench/telemetry", headers={"X-Bench-Token": "secret-bench"}).status_code == 200
    assert c.get("/bench/telemetry?token=secret-bench").status_code == 200
    assert c.get("/bench/stream").status_code == 401
    assert c.post("/bench/chat", json={"message": "hi"}).status_code == 401
    assert c.post("/bench/chat?token=secret-bench", json={"message": "hi"}).status_code == 200
    assert c.post("/bench/marker", json={"note": "x"}).status_code == 401
    assert c.post("/bench/marker", headers={"X-Bench-Token": "secret-bench"}, json={"note": "x"}).status_code == 200


def test_token_unset_is_open(bench, monkeypatch):
    client, *_ = bench
    monkeypatch.delenv("EMBODI_BENCH_TOKEN", raising=False)
    assert client.get("/bench/telemetry").status_code == 200


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def test_cli_bench_parses_documented_one_liner():
    from HIAgent.cli import _build_parser

    a = _build_parser().parse_args([
        "bench", "--backend", "saddle", "--saddle-url", "http://127.0.0.1:8000",
        "--host", "0.0.0.0", "--port", "8080", "--log-dir", "logs/bench",
        "--poll-hz", "4.5", "--token", "abc",
    ])
    assert a.command == "bench"
    assert a.backend == "saddle"
    assert a.saddle_url == "http://127.0.0.1:8000"
    assert a.host == "0.0.0.0" and a.port == 8080
    assert a.log_dir == "logs/bench" and a.poll_hz == 4.5
    assert a.token == "abc"


def test_cli_bench_defaults():
    from HIAgent.cli import _build_parser

    a = _build_parser().parse_args(["bench"])
    assert a.host == "0.0.0.0" and a.port == 8080
    assert a.poll_hz == 4.5 and a.log_dir is None and a.token is None
    b = _build_parser().parse_args(["--backend", "embedded", "bench"])
    assert b.backend == "embedded"


def test_cli_existing_commands_unchanged():
    from HIAgent.cli import _build_parser

    a = _build_parser().parse_args(["once", "hello"])
    assert a.command == "once" and a.message == "hello" and a.backend == "embedded"


# ---------------------------------------------------------------------------
# Afferent snapshot primary path
# ---------------------------------------------------------------------------
class SnapshotReader(FakeReader):
    """Saddle that serves GET /api/v1/afferent/snapshot with real per-seat fields."""

    def get(self, path: str, query: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        if path != "/api/v1/afferent/snapshot":
            return super().get(path, query)
        self.calls.append(path)
        pressed = self.pressed
        seats = []
        for ch, name in enumerate(["torso_front", "torso_lower_front", "torso_upper_left_chest", "torso_upper_right_chest"]):
            hit = pressed and ch == 2
            seats.append({
                "seat": name,
                "channel": ch,
                "device_id": f"i2c1:0x48:ain{ch}",
                "raw": 23874 if hit else -8,
                "force": 0.7287 if hit else 0.0,
                "intensity": 0.7287 if hit else None,
                "residual": "PRESENT" if hit else "QUIET",
                "reason": None,
                "rest_status": "WITNESSED",
                "clipped": bool(hit),
                "afterglow": 0.7287 if hit else None,
                "in_sensations": bool(hit),
                "lingering": False,
            })
        return {
            "ok": True,
            "ts": "2026-12-21T12:00:00+00:00",
            "tick": 42,
            "seats": seats,
            "sensations": [],
            "feel": {"source": "sensory_cortex", "feel_line": "feel: torso_upper_left_chest=0.73", "zones": {"torso_upper_left_chest": 0.7287}, "salient": [{"zone": "torso_upper_left_chest", "intensity": 0.7287}] if pressed else []},
        }


def test_poller_prefers_afferent_snapshot_single_get():
    reader = SnapshotReader()
    poller = TelemetryPoller(reader, None, poll_hz=4.5)
    snap = poller.sample_once()
    assert reader.calls == ["/api/v1/afferent/snapshot"]
    assert snap["telemetry_source"] == "afferent_snapshot"
    seats = {s["seat"]: s for s in snap["seats"]}
    a2 = seats["torso_upper_left_chest"]
    assert a2["raw_counts"] == 23874
    assert a2["state"] == "PRESENT"
    assert a2["rest_status"] == "WITNESSED"
    assert a2["clipped"] is True
    assert a2["device_id"] == "i2c1:0x48:ain2"
    assert seats["torso_front"]["state"] == "QUIET"
    assert seats["torso_front"]["raw_counts"] == -8


def test_poller_falls_back_on_404_and_remembers():
    reader = FakeReader()
    poller = TelemetryPoller(reader, None, poll_hz=4.5)
    snap = poller.sample_once()
    assert snap["telemetry_source"] == "sensations+experience"
    assert reader.calls == ["/api/v1/afferent/snapshot", "/api/v1/sensations", "/api/v1/experience"]
    reader.calls.clear()
    poller.sample_once()
    assert reader.calls == ["/api/v1/sensations", "/api/v1/experience"]


def test_poller_does_not_fall_back_on_403():
    import urllib.error

    class Forbidden(SnapshotReader):
        def get(self, path, query=None):
            if path == "/api/v1/afferent/snapshot":
                self.calls.append(path)
                raise urllib.error.HTTPError(path, 403, "Forbidden", {}, None)  # type: ignore[arg-type]
            return super().get(path, query)

    reader = Forbidden()
    poller = TelemetryPoller(reader, None, poll_hz=4.5)
    snap = poller.sample_once()
    assert snap["saddle_reachable"] is False
    assert snap["saddle_error"] == "HTTP 403"
    assert reader.calls == ["/api/v1/afferent/snapshot"]


def test_snapshot_fields_reach_sse_jsonl_and_digest(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    reader = SnapshotReader()
    rec = BenchSessionRecorder(tmp_path)
    rec.session_start(backend="saddle", model="fake")
    app = create_bench_app(FakeAgent(), saddle_url=reader.base_url, recorder=rec, reader=reader, start_poller=False)
    app.state.poller.sample_once()
    with TestClient(app) as client:
        tel = client.get("/bench/telemetry").json()
        assert tel["telemetry_source"] == "afferent_snapshot"
        with sse_time_bound("test_snapshot_fields_reach_sse_jsonl_and_digest"):
            buf = read_sse_until(app, "/bench/stream", _sse_frame_complete)["body"]
        data_line = next(line for line in buf.splitlines() if line.startswith("data: "))
        sse = json.loads(data_line[len("data: "):])
        a2 = {s["seat"]: s for s in sse["seats"]}["torso_upper_left_chest"]
        assert (a2["raw_counts"], a2["state"], a2["rest_status"], a2["clipped"]) == (23874, "PRESENT", "WITNESSED", True)
        client.post("/bench/marker", json={"note": "press A2"})
        # release -> QUIET, raw back to rest
        reader.pressed = False
        assert app.state.poller.sample_once()["log_reason"] == "change"
    rec.close()
    rows = _read_jsonl(rec.path)
    samples = [x for x in rows if x["t"] == "signal_sample"]
    first = {s["seat"]: s for s in samples[0]["seats"]}["torso_upper_left_chest"]
    assert (first["raw_counts"], first["state"], first["rest_status"], first["clipped"]) == (23874, "PRESENT", "WITNESSED", True)
    last = {s["seat"]: s for s in samples[-1]["seats"]}["torso_upper_left_chest"]
    assert (last["raw_counts"], last["state"], last["clipped"]) == (-8, "QUIET", False)
    marker = next(x for x in rows if x["t"] == "bench_marker")
    assert {s["seat"]: s for s in marker["snapshot"]["seats"]}["torso_upper_left_chest"]["raw_counts"] == 23874
    md = render_markdown(load_records(rec.path), source=str(rec.path))
    assert "| Seat | Ch | Delivered samples | PRESENT samples | Rest status |" in md
    assert "| torso_upper_left_chest | A2 | 1/2 | 1 | WITNESSED |" in md
    assert "23874" in md
    assert "clipped" in md


def test_recorder_logs_raw_change_with_same_intensity(tmp_path):
    rec = BenchSessionRecorder(tmp_path, heartbeat_sec=100.0)
    base = _seat("torso_upper_right_chest", 3, 0.0, delivered=False, raw_counts=4500, state="QUIET")
    assert rec.observe_signal(_snap([base]), now_mono=0.0) == "start"
    drift = _seat("torso_upper_right_chest", 3, 0.0, delivered=False, raw_counts=5200, state="QUIET")
    assert rec.observe_signal(_snap([drift]), now_mono=0.2) == "change"
    rec.close()


def test_ui_renders_residual_fields():
    html = (Path(__file__).resolve().parents[1] / "bench" / "index.html").read_text(encoding="utf-8")
    for needle in ("s.raw_counts", "s.state", "s.rest_status", "s.clipped"):
        assert needle in html
