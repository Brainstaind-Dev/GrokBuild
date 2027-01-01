"""Direct zero-relay LAN bench sidecar.

Serves one zero-build HTML/JS page (`GET /`) that Bob opens from his desktop or
phone on the LAN. Left pane: live read-only signal strip streamed over SSE from
Saddle's existing `GET /api/v1/sensations` + `GET /api/v1/experience`. Right
pane: direct chat with `HigherIntelligenceAgent.turn()` plus a one-line bench
marker. Everything is recorded passively to one UTC JSONL file per session.

Read-only toward Saddle: telemetry only ever issues HTTP GET to Saddle. It never
POSTs, and it never opens the ADS1115 itself (Saddle owns the bus).

What Saddle HTTP exposes per seat today: zone, intensity, temporal quality
(e.g. lingering afterglow), and the SensoryCortex feel zones / feel_line. Raw
ADS1115 counts, residual PRESENT/QUIET, rest_status and clipped live in
`kernel.last_residuals` and are not on any Saddle HTTP response, so the bench
shows them only if a future Saddle response carries them (fields are passed
through when present, shown as "n/a" otherwise).
With Saddle's background tick running (standalone `scripts.server`, default 5 Hz;
`--tick-hz 0` disables), the snapshot tracks pad presses continuously even when
no client calls feel().
"""


import asyncio
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .recorder import BenchSessionRecorder, utc_now_iso

_HERE = Path(__file__).resolve().parent
INDEX_HTML = _HERE / "index.html"

# Seats wired on ADS1115 #1 today (configs/front_fsr_4ch_live.yaml). Shown even
# while quiet; any other zone Saddle reports (future pads, audio) is added live.
DEFAULT_SEATS: Tuple[Tuple[str, int], ...] = (
    ("torso_front", 0),
    ("torso_lower_front", 1),
    ("torso_upper_left_chest", 2),
    ("torso_upper_right_chest", 3),
)

_FSR_FEATURE = re.compile(r"^fsr\.(\d+)$")
_PASSTHROUGH = ("raw_counts", "state", "rest_status", "rest_departure", "clipped")


# ---------------------------------------------------------------------------
# Saddle read-only client
# ---------------------------------------------------------------------------
class SaddleReader:
    """GET-only client for Saddle. No method here can write to the body."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 3.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def get(self, path: str, query: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(
            url,
            headers={"X-API-Key": self.api_key, "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}

    def reachable(self) -> Tuple[bool, Optional[str]]:
        try:
            self.get("/health")
            return True, None
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)


def _tq(s: Dict[str, Any]) -> str:
    tq = s.get("temporal_quality")
    return str(getattr(tq, "value", tq) or "").lower()


def _channel_of(s: Dict[str, Any]) -> Optional[int]:
    for f in s.get("source_features") or []:
        m = _FSR_FEATURE.match(str(f))
        if m:
            return int(m.group(1))
    return None


def build_snapshot(
    sens: Optional[Dict[str, Any]],
    exp: Optional[Dict[str, Any]],
    *,
    known_seats: Tuple[Tuple[str, int], ...] = DEFAULT_SEATS,
) -> Dict[str, Any]:
    """Merge Saddle sensations + experience into per-seat rows for the UI/log."""
    sens = sens or {}
    exp = exp or {}
    experience = exp.get("experience") if isinstance(exp.get("experience"), dict) else {}
    sensations = [s for s in (sens.get("sensations") or []) if isinstance(s, dict)]
    salient = [
        s for s in (experience.get("salient_sensations") or []) if isinstance(s, dict)
    ]
    ap = experience.get("activation_pattern") or {}
    ap = ap if isinstance(ap, dict) else {}
    zones = ap.get("zones") if isinstance(ap.get("zones"), dict) else {}

    rows: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for name, ch in known_seats:
        rows[name] = {"seat": name, "channel": ch}
        order.append(name)

    def row_for(zone: str, s: Dict[str, Any]) -> Dict[str, Any]:
        if zone not in rows:
            rows[zone] = {"seat": zone, "channel": _channel_of(s)}
            order.append(zone)
        elif rows[zone].get("channel") is None:
            rows[zone]["channel"] = _channel_of(s)
        return rows[zone]

    other: List[Dict[str, Any]] = []
    for s in sensations:
        zone = str(s.get("zone") or "")
        if not zone:
            continue
        ch = _channel_of(s)
        if ch is None and zone not in rows:
            other.append(
                {
                    "zone": zone,
                    "intensity": s.get("intensity"),
                    "description": s.get("description"),
                    "category": s.get("category"),
                }
            )
            continue
        r = row_for(zone, s)
        r["in_sensations"] = True
        r["intensity"] = s.get("intensity")
        r["temporal_quality"] = _tq(s)
        r["lingering"] = _tq(s) == "lingering"
        r["description"] = s.get("description")
        for k in _PASSTHROUGH:
            if k in s:
                r[k] = s.get(k)

    for s in salient:
        zone = str(s.get("zone") or "")
        if not zone or (zone not in rows and _channel_of(s) is None):
            continue
        r = row_for(zone, s)
        r["in_feel"] = True
        if r.get("intensity") is None:
            r["intensity"] = s.get("intensity")
        if "temporal_quality" not in r:
            r["temporal_quality"] = _tq(s)
            r["lingering"] = _tq(s) == "lingering"

    seats = []
    for name in order:
        r = rows[name]
        r.setdefault("in_sensations", False)
        r.setdefault("in_feel", False)
        r.setdefault("lingering", False)
        r.setdefault("intensity", None)
        r["feel_zone"] = zones.get(name)
        seats.append(r)
    seats.sort(key=lambda r: (r.get("channel") is None, r.get("channel") or 0, r["seat"]))

    meta = ap.get("meta") if isinstance(ap.get("meta"), dict) else {}
    core = experience.get("affective_core") if isinstance(experience.get("affective_core"), dict) else {}
    feel = {
        "source": exp.get("source"),
        "feel_line": meta.get("feel_line"),
        "source_path": ap.get("source_path"),
        "zones": zones,
        "mood": core.get("overall_mood"),
        "arousal": core.get("arousal"),
        "valence": core.get("valence"),
        "delta_from_last": experience.get("delta_from_last"),
        "reflex_activity": experience.get("reflex_activity"),
        "salient": [
            {
                "zone": s.get("zone"),
                "intensity": s.get("intensity"),
                "temporal_quality": _tq(s),
                "description": s.get("description"),
            }
            for s in salient
        ],
    }
    return {"seats": seats, "other_sensations": other, "feel": feel}


def build_snapshot_from_afferent(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Map Saddle's read-only GET /api/v1/afferent/snapshot into bench seat rows."""
    payload = payload or {}
    seats: List[Dict[str, Any]] = []
    seat_names = set()
    for s in payload.get("seats") or []:
        if not isinstance(s, dict) or not s.get("seat"):
            continue
        row = {
            "seat": str(s.get("seat")),
            "channel": s.get("channel"),
            "device_id": s.get("device_id"),
            "raw_counts": s.get("raw"),
            "force": s.get("force"),
            "intensity": s.get("intensity"),
            "state": s.get("residual"),
            "residual": s.get("residual"),
            "reason": s.get("reason"),
            "rest_status": s.get("rest_status"),
            "rest_departure": s.get("rest_departure"),
            "clipped": bool(s.get("clipped")),
            "afterglow": s.get("afterglow"),
            "in_sensations": bool(s.get("in_sensations")),
            "lingering": bool(s.get("lingering")),
            "temporal_quality": s.get("temporal_quality"),
            "description": s.get("description"),
        }
        seats.append(row)
        seat_names.add(row["seat"])
    feel_in = payload.get("feel") if isinstance(payload.get("feel"), dict) else {}
    zones = feel_in.get("zones") if isinstance(feel_in.get("zones"), dict) else {}
    salient = [x for x in (feel_in.get("salient") or []) if isinstance(x, dict)]
    feel_zones = {str(x.get("zone")) for x in salient if x.get("zone")}
    for row in seats:
        row["feel_zone"] = zones.get(row["seat"])
        row["in_feel"] = row["seat"] in feel_zones
    seats.sort(key=lambda r: (r.get("channel") is None, r.get("channel") or 0, r["seat"]))
    other = [
        {
            "zone": s.get("zone"),
            "intensity": s.get("intensity"),
            "description": s.get("description"),
            "category": s.get("category"),
        }
        for s in (payload.get("sensations") or [])
        if isinstance(s, dict) and s.get("zone") and str(s.get("zone")) not in seat_names
    ]
    feel = {
        "source": feel_in.get("source"),
        "feel_line": feel_in.get("feel_line"),
        "source_path": feel_in.get("source_path"),
        "zones": zones,
        "mood": feel_in.get("mood"),
        "arousal": feel_in.get("arousal"),
        "valence": feel_in.get("valence"),
        "dominant": feel_in.get("dominant"),
        "delta_from_last": feel_in.get("delta_from_last"),
        "reflex_activity": feel_in.get("reflex_activity"),
        "salient": [
            {
                "zone": x.get("zone"),
                "intensity": x.get("intensity"),
                "temporal_quality": x.get("temporal_quality"),
                "description": x.get("description"),
            }
            for x in salient
        ],
        "cached": feel_in.get("cached"),
    }
    return {
        "seats": seats,
        "other_sensations": other,
        "feel": feel,
        "saddle_tick": payload.get("tick"),
        "telemetry_source": "afferent_snapshot",
    }


# ---------------------------------------------------------------------------
# Telemetry poller (one background thread; shared by all SSE clients)
# ---------------------------------------------------------------------------
class TelemetryPoller:
    def __init__(
        self,
        reader: SaddleReader,
        recorder: Optional[BenchSessionRecorder],
        poll_hz: float = 4.5,
    ):
        self.reader = reader
        self.recorder = recorder
        self.poll_hz = max(0.2, float(poll_hz))
        self._latest: Dict[str, Any] = {
            "ts": utc_now_iso(),
            "saddle_reachable": False,
            "saddle_error": "no sample yet",
            "seats": [],
            "feel": None,
        }
        self._seq = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._snapshot_missing = False

    def _read_snapshot(self) -> Dict[str, Any]:
        """Primary: one GET /api/v1/afferent/snapshot. Fallback on 404: sensations + experience."""
        if not self._snapshot_missing:
            try:
                payload = self.reader.get("/api/v1/afferent/snapshot")
                return build_snapshot_from_afferent(payload)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                # Older Saddle without the snapshot endpoint: use the legacy pair.
                self._snapshot_missing = True
        sens = self.reader.get("/api/v1/sensations")
        # This would take the deliver-once auditory cue from the HI; only for older Saddles.
        exp = self.reader.get("/api/v1/experience", {"force": "false"})
        snap = build_snapshot(sens, exp)
        snap["telemetry_source"] = "sensations+experience"
        return snap

    def sample_once(self) -> Dict[str, Any]:
        snap: Dict[str, Any]
        try:
            snap = self._read_snapshot()
            snap["saddle_reachable"] = True
            snap["saddle_error"] = None
        except urllib.error.HTTPError as exc:
            snap = {
                "saddle_reachable": False,
                "saddle_error": f"HTTP {exc.code}",
                "seats": [],
                "feel": None,
            }
        except Exception as exc:  # noqa: BLE001
            snap = {
                "saddle_reachable": False,
                "saddle_error": str(exc),
                "seats": [],
                "feel": None,
            }
        snap["ts"] = utc_now_iso()
        if self.recorder is not None:
            snap["log_reason"] = self.recorder.observe_signal(
                snap, now_mono=time.monotonic()
            )
        with self._lock:
            self._seq += 1
            snap["seq"] = self._seq
            self._latest = snap
        return snap

    def latest(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._latest)

    def _run(self) -> None:
        period = 1.0 / self.poll_hz
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self.sample_once()
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(max(0.0, period - (time.monotonic() - t0)))

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="bench-telemetry", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


# ---------------------------------------------------------------------------
# Mind turn capture: exact feel()/tool payloads the mind saw
# ---------------------------------------------------------------------------
class TurnCapture:
    """Temporarily wrap backend.feel and registry.dispatch for one turn."""

    def __init__(self, agent: Any):
        self.agent = agent
        self.feel_payloads: List[Dict[str, Any]] = []
        self.tool_calls: List[Dict[str, Any]] = []
        self._restore: List[Callable[[], None]] = []

    def __enter__(self) -> "TurnCapture":
        backend = getattr(self.agent, "backend", None)
        if backend is not None and callable(getattr(backend, "feel", None)):
            orig_feel = backend.feel

            def feel(force: bool = False, *a: Any, **kw: Any) -> Any:
                res = orig_feel(force, *a, **kw)
                self.feel_payloads.append({"via": "backend.feel", "force": force, "result": res})
                return res

            backend.feel = feel
            self._restore.append(lambda: backend.__dict__.pop("feel", None))
        registry = getattr(self.agent, "registry", None)
        if registry is not None and callable(getattr(registry, "dispatch", None)):
            orig_dispatch = registry.dispatch

            def dispatch(name: str, arguments: Any = None) -> Any:
                res = orig_dispatch(name, arguments)
                parsed: Any = res
                if isinstance(res, str):
                    try:
                        parsed = json.loads(res)
                    except json.JSONDecodeError:
                        parsed = res
                self.tool_calls.append({"name": name, "args": arguments, "result": parsed})
                return res

            registry.dispatch = dispatch
            self._restore.append(lambda: registry.__dict__.pop("dispatch", None))
        return self

    def __exit__(self, *exc: Any) -> None:
        for fn in reversed(self._restore):
            fn()
        self._restore.clear()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
def create_bench_app(
    agent: Any,
    *,
    saddle_url: str,
    saddle_api_key: str = "reflexkernel-dev",
    recorder: Optional[BenchSessionRecorder] = None,
    poll_hz: float = 4.5,
    token: Optional[str] = None,
    reader: Optional[SaddleReader] = None,
    start_poller: bool = True,
):
    try:
        from fastapi import FastAPI, HTTPException, Request
        from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "Bench requires fastapi + uvicorn: pip install -e 'EmbodI/ReflexKernel[server]'"
        ) from e

    reader = reader or SaddleReader(saddle_url, saddle_api_key)
    poller = TelemetryPoller(reader, recorder, poll_hz=poll_hz)
    turn_lock = threading.Lock()
    token = token or None

    from contextlib import asynccontextmanager

    # Set when the app shuts down, so open SSE streams end instead of holding shutdown.
    stream_stop = asyncio.Event()

    @asynccontextmanager
    async def lifespan(app: Any):
        stream_stop.clear()
        if start_poller:
            poller.start()
        yield
        stream_stop.set()
        poller.stop()

    app = FastAPI(title="Embodi LAN Bench", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.poller = poller
    app.state.recorder = recorder
    app.state.stream_stop = stream_stop

    def _check_token(request: Any) -> None:
        if not token:
            return
        given = request.headers.get("x-bench-token") or request.query_params.get("token") or ""
        if not hmac.compare_digest(str(given), str(token)):
            raise HTTPException(status_code=401, detail="bench token required")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> Any:
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))

    @app.get("/bench/health")
    async def health() -> Any:
        ok, err = await asyncio.to_thread(reader.reachable)
        cfg = getattr(agent, "config", None)
        return {
            "ok": True,
            "auth_required": bool(token),
            "saddle_url": reader.base_url,
            "saddle_reachable": ok,
            "saddle_error": err,
            "log_path": str(recorder.path) if recorder is not None else None,
            "poll_hz": poller.poll_hz,
            "backend": getattr(cfg, "backend", None),
            "model": getattr(cfg, "model", None),
            "mind_started": bool(getattr(agent, "_started", False)),
        }

    @app.get("/bench/telemetry")
    async def telemetry(request: Request) -> Any:
        _check_token(request)
        return JSONResponse(poller.latest())

    @app.get("/bench/stream")
    async def stream(request: Request) -> Any:
        _check_token(request)
        period = 1.0 / poller.poll_hz
        app.state.stream_loop = asyncio.get_running_loop()

        async def gen():
            last_seq = -1
            last_beat = time.monotonic()
            yield "retry: 2000\n\n"
            while not stream_stop.is_set():
                if await request.is_disconnected():
                    break
                snap = poller.latest()
                if snap.get("seq") != last_seq:
                    last_seq = snap.get("seq")
                    yield f"event: telemetry\ndata: {json.dumps(snap, default=str)}\n\n"
                    last_beat = time.monotonic()
                elif time.monotonic() - last_beat > 10.0:
                    yield ": keepalive\n\n"
                    last_beat = time.monotonic()
                # Wake at once on shutdown instead of sleeping out the poll period.
                try:
                    await asyncio.wait_for(stream_stop.wait(), timeout=period / 2.0)
                except asyncio.TimeoutError:
                    pass

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/bench/chat")
    async def chat(request: Request) -> Any:
        _check_token(request)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        message = str((body or {}).get("message") or "").strip()
        if not message:
            raise HTTPException(status_code=400, detail="message is required")
        if not getattr(agent, "_started", False):
            raise HTTPException(status_code=503, detail="mind is not started")

        def _turn() -> Dict[str, Any]:
            with turn_lock:
                before = poller.latest()
                t0 = time.perf_counter()
                err: Optional[str] = None
                reply = ""
                with TurnCapture(agent) as cap:
                    try:
                        reply = agent.turn(message)
                    except Exception as exc:  # noqa: BLE001
                        err = str(exc)
                latency_ms = (time.perf_counter() - t0) * 1000.0
                if recorder is not None:
                    recorder.mind_turn(
                        user=message,
                        reply=reply,
                        latency_ms=latency_ms,
                        feel_payloads=cap.feel_payloads,
                        tool_calls=cap.tool_calls,
                        error=err,
                        snapshot=before,
                    )
                return {
                    "ok": err is None,
                    "message": message,
                    "reply": reply,
                    "latency_ms": round(latency_ms, 1),
                    "feel_payloads": cap.feel_payloads,
                    "tool_calls": cap.tool_calls,
                    "error": err,
                    "ts": utc_now_iso(),
                }

        return JSONResponse(await asyncio.to_thread(_turn))

    @app.post("/bench/marker")
    async def marker(request: Request) -> Any:
        _check_token(request)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        body = body or {}
        label = str(body.get("label") or "").strip()
        note = str(body.get("note") or body.get("text") or "").strip()
        if not label and not note:
            raise HTTPException(status_code=400, detail="label or note is required")
        snap = poller.latest()
        if recorder is None:
            return {"ok": True, "recorded": False, "ts": utc_now_iso(), "label": label, "note": note}
        rec = recorder.bench_marker(label=label, note=note, snapshot=snap)
        return {"ok": True, "recorded": True, **rec}

    return app


def run_bench_server(app: Any, host: str = "0.0.0.0", port: int = 8080) -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")


def token_from_env() -> Optional[str]:
    tok = os.environ.get("EMBODI_BENCH_TOKEN", "").strip()
    return tok or None
