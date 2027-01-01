"""
Production-grade FastAPI + WebSocket server for remote higher intelligences.

This module provides:
- Full REST API matching the PythonAPI and kernel.command() surface.
- WebSocket real-time event streaming (implemented after core REST).
- API key authentication via X-API-Key header.
- CORS support.
- Basic rate limiting (in-memory).
- Excellent auto-generated OpenAPI docs at /docs.
- Clean separation so local use (PythonAPI, demo, Pygame) is completely unaffected.

Usage (standalone):
    from reflexkernel import ReflexKernel
    from reflexkernel.config import load_config
    from reflexkernel.interface.server import create_app, run_server

    cfg = load_config("configs/sim_only.yaml")
    kernel = ReflexKernel(config=cfg)
    app = create_app(kernel, cfg.interface.server)
    # then uvicorn or run_server(app, ...)

Or via the scripts/server.py CLI.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import math
import os
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Optional, Set

from ..config import ServerConfig
from ..kernel import ReflexKernel
from .models import (
    AckResponse,
    BeginDemo,
    BeginDemoRequest,
    CommandRequest,
    EndDemo,
    EndDemoRequest,
    EventMessage,
    InjectStimulus,
    InjectStimulusRequest,
    Reward,
    RewardRequest,
    StateResponse,
    Step,
    StepRequest,
    StepResponse,
    ThoughtSeed,
    ThoughtSeedRequest,
    SensationsResponse,
)
from ..abstraction import VirtualSensorSimulator
from ..abstraction.schema import DetailLevel, Sensation, AbstractionOutput

# FastAPI imports are attempted at import time but the module remains usable
# without the [server] extra (symbols that require FastAPI are only used when
# the server is explicitly started).
_FASTAPI_AVAILABLE = False
try:
    from fastapi import (
        Depends,
        FastAPI,
        Header,
        HTTPException,
        Request,
        WebSocket,
        WebSocketDisconnect,
        status,
    )
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse
    _FASTAPI_AVAILABLE = True
except ImportError:
    # Will be checked inside create_app / run_server
    pass

logger = logging.getLogger("reflexkernel.server")


# ------------------------------------------------------------------
# Simple in-memory rate limiter (token bucket style, per key)
# ------------------------------------------------------------------

class SimpleRateLimiter:
    """Very lightweight rate limiter. Not distributed, sufficient for single-server dev/prod small setups."""

    def __init__(self, requests_per_minute: int = 120):
        self.requests_per_minute = requests_per_minute
        self.window = 60.0
        self._buckets: Dict[str, deque] = defaultdict(deque)

    def is_allowed(self, key: str) -> bool:
        now = time.time()
        bucket = self._buckets[key]
        # Remove old timestamps
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        if len(bucket) < self.requests_per_minute:
            bucket.append(now)
            return True
        return False


# ------------------------------------------------------------------
# Authentication
# ------------------------------------------------------------------

def _make_auth_dependency(server_config: ServerConfig):
    """Factory that returns a FastAPI dependency closed over the expected key."""
    async def get_api_key(
        x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    ) -> str:
        expected = server_config.api_key if server_config else "reflexkernel-dev"
        if not x_api_key or x_api_key != expected:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-API-Key",
                headers={"WWW-Authenticate": "ApiKey"},
            )
        return x_api_key
    return get_api_key


# ------------------------------------------------------------------
# Event Broadcaster (for WebSocket + future use)
# ------------------------------------------------------------------

class EventBroadcaster:
    """Lightweight pub/sub for server clients.

    Clients (WebSocket connections) register queues. The server (or kernel)
    calls broadcast() to push to all active subscribers.
    """

    def __init__(self):
        self._subscribers: Set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        async with self._lock:
            self._subscribers.add(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        async with self._lock:
            self._subscribers.discard(q)

    async def broadcast(self, event: Dict[str, Any]) -> None:
        async with self._lock:
            dead = []
            for q in list(self._subscribers):
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    # Drop oldest if full (simple backpressure)
                    try:
                        q.get_nowait()
                        q.put_nowait(event)
                    except Exception:
                        dead.append(q)
                except Exception:
                    dead.append(q)
            for d in dead:
                self._subscribers.discard(d)


# ------------------------------------------------------------------
# FastAPI Application Factory
# ------------------------------------------------------------------

DEFAULT_LIVE_TICK_HZ = 5.0  # standalone Saddle CLI default; 4-ch ADS1115 sweep is ~60-70 ms


def parse_tick_hz(value: Any) -> Optional[float]:
    """Normalize a background-tick rate.

    None or "" -> None (disabled). 0 -> None (disabled). Must be a finite,
    non-negative number; anything else raises ValueError.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"tick_hz must be a number, got {value!r}")
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        hz = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"tick_hz must be a number, got {value!r}") from exc
    if not math.isfinite(hz) or hz < 0:
        raise ValueError(f"tick_hz must be a finite number >= 0, got {value!r}")
    return hz if hz > 0 else None


def resolve_tick_hz(cli_value: Any = None, environ: Optional[Dict[str, str]] = None) -> Optional[float]:
    """CLI --tick-hz > SADDLE_TICK_HZ env > live default (5.0 Hz). 0 disables."""
    env = os.environ if environ is None else environ
    if cli_value is not None:
        return parse_tick_hz(cli_value)
    if env.get("SADDLE_TICK_HZ") not in (None, ""):
        return parse_tick_hz(env.get("SADDLE_TICK_HZ"))
    return DEFAULT_LIVE_TICK_HZ


def create_app(
    kernel: Optional[ReflexKernel] = None,
    server_config: Optional[ServerConfig] = None,
    broadcaster: Optional[EventBroadcaster] = None,
    tick_hz: Optional[float] = None,
) -> "FastAPI":
    """
    Create a configured FastAPI application wired to a ReflexKernel instance.

    If kernel is None, a default simulation kernel will be created (for quick testing).
    tick_hz: background body tick rate in Hz. None (default) or 0 disables it, so
        the body only advances when a request drives it (deterministic tests).
        When > 0, a lifespan thread steps the body at that rate, so cached
        state (GET /api/v1/afferent/snapshot, /sensations, /experience) stays
        live with no client feel() calls. Standalone CLI default: 5.0 Hz.
    """
    # Local import so the package can be imported without [server] extras
    try:
        from fastapi import (
            Depends,
            FastAPI,
            Header,
            HTTPException,
            WebSocket,
            WebSocketDisconnect,
            status,
        )
        from fastapi.middleware.cors import CORSMiddleware
    except ImportError as e:
        raise RuntimeError(
            "FastAPI server requires optional dependencies. Install with: pip install -e .[server]"
        ) from e

    if server_config is None:
        server_config = ServerConfig()

    if kernel is None:
        # Lazy default for standalone quick starts / testing
        from ..config import load_config

        default_cfg = load_config()
        kernel = ReflexKernel(config=default_cfg)
        logger.warning("No kernel provided to create_app(); created a default one.")

    if broadcaster is None:
        broadcaster = EventBroadcaster()

    tick_hz = parse_tick_hz(tick_hz)

    # Shared VirtualSensorSimulator so that signals received via the Saddle (interface)
    # can drive the abstraction layer. This lets coherent sensations be produced as part
    # of processing web/Grok inputs, and the resulting stimuli can affect the kernel
    # state, reflexes, and thus the visualization.
    virtual_sim = VirtualSensorSimulator()

    # Optional Sensory Cortex (soft import — never hard-require for Saddle boot)
    _cortex_holder: Dict[str, Any] = {"cortex": None, "last_experience": None}
    try:
        import sys
        from pathlib import Path as _Path

        # interface/server.py → …/GrokBuild (parents: interface, reflexkernel, src, ReflexKernel, EmbodI, GrokBuild)
        _grok_root = _Path(__file__).resolve().parents[5]
        if str(_grok_root) not in sys.path:
            sys.path.insert(0, str(_grok_root))
        from SensoryCortex.integration import try_create_cortex  # type: ignore
        from reflexkernel.interface.python_api import PythonAPI as _PyAPI

        _cortex_holder["cortex"] = try_create_cortex(
            mode="embedded", bind_api=_PyAPI(kernel, virtual_sim=virtual_sim)
        )
        if _cortex_holder["cortex"] is not None:
            logger.info("Sensory Cortex attached to Saddle (embedded mode)")
    except Exception as _cortex_exc:
        logger.debug("Sensory Cortex not attached: %s", _cortex_exc)

    def _feed_cortex(last_out: Optional[AbstractionOutput] = None) -> None:
        cortex = _cortex_holder.get("cortex")
        if cortex is None:
            return
        from ..perception.hardware_sensor import physical_seat_active

        body = None
        sens = None
        if hasattr(kernel, "get_last_sensations"):
            cached = list(kernel.get_last_sensations() or [])
            if cached:
                sens = cached
            elif physical_seat_active(kernel):
                # Honest empty: do not costume with virtual last_out.
                sens = []
        if last_out is not None:
            if sens is None:
                sens = list(last_out.sensations or [])[:3]
            if last_out.state_summary is not None:
                body = (
                    last_out.state_summary.to_dict()
                    if hasattr(last_out.state_summary, "to_dict")
                    else None
                )
        try:
            from SensoryCortex.integration import experience_to_dict, feed_cortex_from_kernel

            update = feed_cortex_from_kernel(
                cortex,
                kernel,
                body_state=body,
                sensations=sens,
                respect_gate=True,
                force=False,
            )
            exp = experience_to_dict(update)
            if exp is not None:
                _cortex_holder["last_experience"] = exp
        except Exception as exc:
            logger.debug("Cortex feed failed (non-fatal): %s", exc)

    # One lock serializes every body mutation/drive and every cached-state read
    # so background ticks, HTTP feel()/step calls and read-only snapshots never
    # interleave or observe half-updated caches. RLock: drive calls nest safely.
    body_lock = threading.RLock()
    loop_holder: Dict[str, Any] = {"loop": None}
    tick_state: Dict[str, Any] = {"count": 0, "errors": 0, "thread": None, "stop": None}

    def _drive_abstraction_and_feed(num_steps: int = 1):
        with body_lock:
            return _drive_abstraction_and_feed_unlocked(num_steps)

    def _drive_abstraction_and_feed_unlocked(num_steps: int = 1):
        """Tick the body (hardware poll + optional virtual theater) and refresh HI feel-cache.

        Kernel.step always runs so Pad-Read / Tick-Door can write feel-cache.
        Virtual sensations fill remaining slots; they must not clobber a live physical hold.
        """
        from ..perception.hardware_sensor import physical_seat_active

        last_out = None
        if physical_seat_active(kernel):
            # Live physical seat (e.g. --live touch-only FSR): the virtual theater is
            # not wired to anything. Tick the body without synthetic extras so virtual
            # ambient_temp/body_temp, motion and body_state_summary never drive the
            # kernel's reflexes (autonomic -> breath_depth) or felt state.
            for _ in range(max(1, num_steps)):
                kernel.step()
            # The hardware poll inside kernel.step already wrote only physical
            # sensations to the feel-cache; nothing virtual is merged in.
            if hasattr(kernel, "set_last_abstraction"):
                kernel.set_last_abstraction(None)
            _feed_cortex(None)
            return None
        for _ in range(max(1, num_steps)):
            raw = virtual_sim.read_all()
            out: AbstractionOutput = virtual_sim.process(raw)
            last_out = out
            from ..abstraction.bridge import abstraction_to_stimuli

            extras = abstraction_to_stimuli(out)
            kernel.step(extra_stimuli=extras or None)
        if last_out is not None:
            from ..perception.hardware_sensor import merge_feel_cache, physical_seat_active

            physical = []
            if hasattr(kernel, "get_last_sensations"):
                physical = list(kernel.get_last_sensations() or [])
            virtual = list(last_out.sensations or [])
            feel_cap = max(3, len(physical))
            merged = merge_feel_cache(
                physical,
                virtual,
                max_count=feel_cap,
                physical_seat=physical_seat_active(kernel),
            )
            if hasattr(kernel, "set_last_sensations"):
                kernel.set_last_sensations(merged, max_count=feel_cap)
            else:
                kernel._last_sensations = merged[:feel_cap]
            if hasattr(kernel, "set_last_abstraction"):
                kernel.set_last_abstraction(last_out)
            _feed_cortex(last_out)
        return last_out  # caller can use the sensations if desired

    def _feel_cache_dicts(max_count: int = 3) -> List[Dict[str, Any]]:
        """Saddle mouth: merged feel-cache, not virtual last_out alone."""
        raw = []
        if hasattr(kernel, "get_last_sensations"):
            raw = list(kernel.get_last_sensations() or [])
        out: List[Dict[str, Any]] = []
        for s in raw[: max(0, int(max_count))]:
            if hasattr(s, "to_dict"):
                out.append(s.to_dict())
            elif hasattr(s, "model_dump"):
                out.append(s.model_dump(mode="json"))
            elif isinstance(s, dict):
                out.append(s)
        return out

    # Rate limiter
    rate_limiter = SimpleRateLimiter(server_config.rate_limit_per_minute)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Startup
        logger.info("ReflexKernel server starting (server enabled=%s)", server_config.enabled)
        if not kernel._running:  # type: ignore[attr-defined]
            kernel.start()
        # Initial drive of abstraction so the visualization has some sensation data from the start
        try:
            _drive = app.state._drive_abstraction_and_feed
            _drive(3)
        except Exception:
            pass
        loop_holder["loop"] = asyncio.get_running_loop()
        if tick_hz:
            stop_event = threading.Event()
            period = 1.0 / float(tick_hz)

            def _background_tick_loop() -> None:
                logger.info("Saddle background tick started at %.3f Hz", tick_hz)
                while not stop_event.is_set():
                    t0 = time.monotonic()
                    try:
                        _drive_abstraction_and_feed(1)
                        tick_state["count"] += 1
                    except Exception as exc:  # keep ticking through transient read errors
                        tick_state["errors"] += 1
                        logger.warning("Saddle background tick failed (continuing): %s", exc)
                    stop_event.wait(max(0.0, period - (time.monotonic() - t0)))
                logger.info("Saddle background tick stopped")

            thread = threading.Thread(
                target=_background_tick_loop, name="saddle-background-tick", daemon=True
            )
            tick_state["stop"] = stop_event
            tick_state["thread"] = thread
            thread.start()
        yield
        # Shutdown
        logger.info("ReflexKernel server shutting down...")
        stop_event = tick_state.get("stop")
        thread = tick_state.get("thread")
        if stop_event is not None:
            stop_event.set()
        if thread is not None:
            thread.join(timeout=5.0)
            if thread.is_alive():
                logger.warning("Saddle background tick thread did not stop within 5 s")
        tick_state["thread"] = None
        tick_state["stop"] = None
        loop_holder["loop"] = None
        if kernel._running:  # type: ignore[attr-defined]
            kernel.stop()

    app = FastAPI(
        title="ReflexKernel Remote API",
        description=(
            "Remote control surface (Saddle) for ReflexKernel — the low-level trainable nervous system.\n\n"
            "PRIMARY FOR HIGHER INTELLIGENCE: Use GET /api/v1/state and /api/v1/sensations (default detail=normal) "
            "to receive coherent rich Sensation objects (structured + natural descriptions, zone-aware, arousal-modulated) "
            "and BodyStateSummary. This is the clean 'felt body' view — not raw sensors.\n\n"
            "GET /api/v1/experience returns the Sensory Cortex HI package (mood, deltas, trend) when available.\n\n"
            "Higher intelligences (Grok, agents, LLMs) can use this API to feel stimuli, "
            "trigger and observe reflexes, teach new behaviors via demonstration, and send rewards.\n\n"
            "Authentication: Include header `X-API-Key: <your-key>` (default dev key: reflexkernel-dev).\n\n"
            "See /docs for interactive Swagger UI."
        ),
        version="0.2.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_tags=[
            {"name": "Control", "description": "Core operations: thought, reward, demo, step, state."},
            {"name": "Cortex", "description": "Sensory Cortex HI packaging (experience, trend)."},
            {"name": "Events", "description": "WebSocket real-time streaming."},
        ],
        lifespan=lifespan,
    )

    # Expose shared objects so endpoints and background logic can drive sensations from interface inputs
    app.state.kernel = kernel
    app.state.virtual_sim = virtual_sim
    app.state._drive_abstraction_and_feed = _drive_abstraction_and_feed
    app.state.broadcaster = broadcaster
    app.state.cortex = _cortex_holder.get("cortex")
    app.state.cortex_holder = _cortex_holder

    # CORS - important for browser-based clients and local testing
    app.add_middleware(
        CORSMiddleware,
        allow_origins=server_config.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------
    # Dependencies
    # ------------------------------------------------------------------

    get_api_key = _make_auth_dependency(server_config)

    async def require_auth(x_api_key: Optional[str] = Header(None, alias="X-API-Key")) -> str:
        return await get_api_key(x_api_key)

    async def check_rate_limit(x_api_key: str = Depends(require_auth)) -> str:
        if server_config.enable_rate_limit:
            if not rate_limiter.is_allowed(x_api_key or "anonymous"):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please slow down.",
                )
        return x_api_key

    # ------------------------------------------------------------------
    # REST Endpoints
    # ------------------------------------------------------------------

    @app.post("/api/v1/thought", response_model=AckResponse, tags=["Control"])
    def inject_thought(
        body: ThoughtSeedRequest,
        _: str = Depends(check_rate_limit),
    ) -> AckResponse:
        """Inject a thought / affective seed (equivalent to inject_thought_seed).

        When a signal arrives from the higher intelligence (e.g. via Grok Web bridge),
        we also drive the shared virtual abstraction layer. This produces coherent sensations
        as part of the interface processing, and the resulting stimuli are fed to the kernel
        so the visualization (and reflexes) can reflect the sensations.
        """
        with body_lock:
            logger.info("Remote thought seed received: %s", {k: v for k, v in body.model_dump().items() if v is not None})
            kernel.inject_thought_seed(body.model_dump(exclude_unset=True))
            # Drive abstraction from the interface so sensations are generated and reflected in viz
            try:
                _drive = app.state._drive_abstraction_and_feed
                _drive(2)
            except Exception as e:
                logger.debug("Abstraction drive on thought failed (non-fatal): %s", e)
            return AckResponse(ok=True)

    @app.post("/api/v1/reward", response_model=AckResponse, tags=["Control"])
    def send_reward_endpoint(
        body: RewardRequest,
        _: str = Depends(check_rate_limit),
    ) -> AckResponse:
        """Send a scalar reward signal to the learner."""
        with body_lock:
            logger.info("Remote reward: value=%.3f reason=%s", body.value, body.reason)
            kernel.send_reward(body.value, body.reason, body.window_steps)
            return AckResponse(ok=True)

    @app.post("/api/v1/demo/begin", response_model=AckResponse, tags=["Control"])
    def begin_demo(
        body: BeginDemoRequest,
        _: str = Depends(check_rate_limit),
    ) -> AckResponse:
        """Start recording a demonstration for imitation learning."""
        with body_lock:
            name = body.name
            kernel.begin_demonstration(name)
            logger.info("Remote demo begin: %s", name)
            return AckResponse(ok=True, demo=name)

    @app.post("/api/v1/demo/end", response_model=AckResponse, tags=["Control"])
    def end_demo(
        body: EndDemoRequest = EndDemoRequest(),
        _: str = Depends(check_rate_limit),
    ) -> AckResponse:
        """End the current demonstration and ingest it into the learner."""
        with body_lock:
            outcome = body.outcome
            name = kernel.end_demonstration(outcome)
            logger.info("Remote demo ended: %s", name)
            return AckResponse(ok=True, ended=name)

    @app.post("/api/v1/stimulus", response_model=AckResponse, tags=["Control"])
    def inject_stimulus_endpoint(
        body: InjectStimulusRequest,
        _: str = Depends(check_rate_limit),
    ) -> AckResponse:
        """Inject a raw stimulus (useful for remote simulation of world events).

        Signals received via the Saddle also drive the abstraction layer so that
        the generated rich sensations can influence the kernel and be reflected
        in the visualization.
        """
        with body_lock:
            stim_dict = body.model_dump(exclude_unset=True)
            from ..types import Stimulus  # local import to avoid circular issues at top level

            try:
                stim = Stimulus.from_dict(stim_dict)
            except Exception:
                stim = Stimulus(modality=body.modality, data=body.data, confidence=body.confidence, source=body.source)
            kernel.step(extra_stimuli=[stim])
            # Drive abstraction so interface-received signals produce sensations that the body/viz can reflect
            try:
                _drive = app.state._drive_abstraction_and_feed
                _drive(1)
            except Exception as e:
                logger.debug("Abstraction drive on stimulus failed (non-fatal): %s", e)
            return AckResponse(ok=True)

    @app.get("/api/v1/state", response_model=StateResponse, tags=["Control"])
    def get_state_endpoint(
        detail_level: str = "normal",
        _: str = Depends(check_rate_limit),
    ) -> StateResponse:
        """Return the current observable state of the kernel.

        Richer output (coherent sensations + state_summary) is exposed prominently.
        Defaults to normal detail + capped sensations so higher intelligence receives
        meaningful felt-body info without overload.
        """
        with body_lock:
            state = kernel.get_state()
            dl = DetailLevel(detail_level) if detail_level in ("normal", "enhanced", "diagnostic") else DetailLevel.NORMAL
            # One-Body: consume drive return. Never mint a twin VirtualSensorSimulator.
            out = None
            try:
                _drive = app.state._drive_abstraction_and_feed
                out = _drive(1)
            except Exception:
                out = getattr(kernel, "get_last_abstraction", lambda: None)()
            if out is None:
                out = getattr(kernel, "get_last_abstraction", lambda: None)()
            _n_cached = len(kernel.get_last_sensations()) if hasattr(kernel, "get_last_sensations") else 0
            sensations = _feel_cache_dicts(max(3, _n_cached))
            from ..perception.hardware_sensor import physical_body_state, physical_seat_active

            if physical_seat_active(kernel):
                summary = physical_body_state(kernel, dl.value)
            else:
                summary = out.state_summary.to_dict() if out is not None and out.state_summary else {}
                summary["detail_level"] = dl.value
            resp = StateResponse(**state)
            resp.sensations = sensations
            resp.state_summary = summary
            return resp


    @app.get("/api/v1/sensations", response_model=SensationsResponse, tags=["Control"])
    def get_sensations_endpoint(
        detail_level: str = "normal",
        _: str = Depends(check_rate_limit),
    ) -> SensationsResponse:
        """Dedicated endpoint for richer coherent sensations (with all structured fields: category, temporal, textures, arousal_modulated_richness, zone_character, etc.) + summary.

        This is the prominent, preferred path for higher intelligence / Saddle to consume the synthesized body experience.
        Default normal keeps it lightweight and non-overloading; use enhanced/diagnostic only when needed.
        Sensations are capped.
        """
        with body_lock:
            dl = DetailLevel(detail_level) if detail_level in ("normal", "enhanced", "diagnostic") else DetailLevel.NORMAL
            # One-Body: consume drive return. Never mint a twin sim on GET.
            out = None
            try:
                _drive = app.state._drive_abstraction_and_feed
                out = _drive(1)
            except Exception:
                out = getattr(kernel, "get_last_abstraction", lambda: None)()
            if out is None:
                out = getattr(kernel, "get_last_abstraction", lambda: None)()
            _n_cached = len(kernel.get_last_sensations()) if hasattr(kernel, "get_last_sensations") else 0
            sensations = _feel_cache_dicts(max(3, _n_cached))
            from ..perception.hardware_sensor import physical_body_state, physical_seat_active

            if physical_seat_active(kernel):
                summary = physical_body_state(kernel, dl.value)
            else:
                summary = out.state_summary.to_dict() if out is not None and out.state_summary else {}
                summary["detail_level"] = dl.value
            return SensationsResponse(detail_level=dl.value, sensations=sensations, state_summary=summary)

    @app.get("/api/v1/experience", tags=["Cortex"])
    def get_experience_endpoint(
        force: bool = False,
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        """Return Sensory Cortex HI package (mood, salient sensations, delta, trend).

        Soft-dependent: if Cortex is not available, returns available cached experience
        or builds a minimal envelope from sensations/state.
        """
        with body_lock:
            try:
                _drive = app.state._drive_abstraction_and_feed
                _drive(1)
            except Exception:
                pass

            holder = getattr(app.state, "cortex_holder", None) or {}
            cortex = getattr(app.state, "cortex", None) or holder.get("cortex")
            if cortex is not None:
                try:
                    from SensoryCortex.adapters import from_kernel
                    from SensoryCortex.integration import experience_to_dict

                    coherent = from_kernel(kernel)
                    update = cortex.process_coherent_input(
                        coherent, respect_gate=not force, force=force
                    )
                    exp = experience_to_dict(update) or holder.get("last_experience")
                    if exp is not None:
                        holder["last_experience"] = exp
                        from SensoryCortex.integration import deliver_auditory_cues

                        exp = deliver_auditory_cues(exp)
                        return {"ok": True, "experience": exp, "source": "sensory_cortex"}
                except Exception as exc:
                    logger.debug("experience endpoint cortex path failed: %s", exc)

            # Fallback: raw sensations package without Cortex
            sens = []
            if hasattr(kernel, "get_last_sensations"):
                for s in kernel.get_last_sensations():
                    if hasattr(s, "to_dict"):
                        sens.append(s.to_dict())
                    elif isinstance(s, dict):
                        sens.append(s)
            state = kernel.get_state()
            return {
                "ok": True,
                "experience": {
                    "affective_core": state.get("context"),
                    "salient_sensations": sens,
                    "source": "fallback_no_cortex",
                },
                "source": "fallback",
            }

    # ------------------------------------------------------------------
    # Mind-chosen kept sounds (keep_sound / recall_sound)
    # ------------------------------------------------------------------
    @app.post("/api/v1/auditory/keep", tags=["Cortex"])
    def keep_sound_endpoint(
        payload: Optional[Dict[str, Any]] = None,
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        """Save the current in-memory pre-roll clip and its moment to local disk."""
        from ..perception.kept_sounds import keep_sound

        note = (payload or {}).get("note") if isinstance(payload, dict) else None
        return keep_sound(note=note)

    @app.get("/api/v1/auditory/kept", tags=["Cortex"])
    def recall_sound_endpoint(
        sound_id: Optional[str] = None,
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        """List kept sounds or return one kept sound's moment and clip metadata.

        Reads local disk only. Never drains the live ear or takes wake cues.
        """
        from ..perception.kept_sounds import recall_sound

        return recall_sound(sound_id=sound_id)

    @app.get("/api/v1/auditory/conversations", tags=["Cortex"])
    def recall_heard_conversations_endpoint(
        query: Optional[str] = None,
        conversation_id: Optional[str] = None,
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        """Recall non-faded heard conversations or kept spans. Never drains live ears."""
        from HIAgent.memory.heard_conversations import default_heard_conversation_store

        return default_heard_conversation_store().recall(query=query, conversation_id=conversation_id)

    @app.post("/api/v1/auditory/conversations/significant", tags=["Cortex"])
    def mark_heard_conversation_significant_endpoint(
        payload: Optional[Dict[str, Any]] = None,
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        """Mark a heard conversation or utterance span as significant (never fades)."""
        from HIAgent.memory.heard_conversations import default_heard_conversation_store

        body = payload if isinstance(payload, dict) else {}
        cid = str(body.get("conversation_id") or "")
        return default_heard_conversation_store().mark_significant(
            conversation_id=cid,
            utterance_range=body.get("utterance_range"),
            why=body.get("why"),
        )

    # ------------------------------------------------------------------
    # Read-only afferent snapshot (bench telemetry)
    # ------------------------------------------------------------------
    _LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient", "::ffff:127.0.0.1"}

    def _enum_value(v: Any) -> Any:
        return getattr(v, "value", v)

    def _cached_sensation_dicts() -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if hasattr(kernel, "get_last_sensations"):
            for s in list(kernel.get_last_sensations() or []):
                if hasattr(s, "to_dict"):
                    out.append(s.to_dict())
                elif isinstance(s, dict):
                    out.append(dict(s))
        return out

    @app.get("/api/v1/afferent/snapshot", tags=["Control"])
    def afferent_snapshot_endpoint(
        request: Request,
        _: str = Depends(require_auth),
    ) -> Dict[str, Any]:
        """Read-only bench telemetry: cached per-seat afferent readings + cached feel.

        Localhost-only. Exempt from the per-key rate limit so a ~4.5 Hz bench
        poll never returns 429 and never spends the mind's request budget.
        Never steps the kernel and never drives abstraction: it only reads
        records the last tick already produced (HardwareSensor.last_records,
        kernel feel-cache, cached SensoryCortex experience).
        """
        client_host = request.client.host if request.client is not None else ""
        if client_host not in _LOOPBACK_HOSTS:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="afferent snapshot is localhost-only",
            )

        # Read under the body lock so a background tick or feel() cannot
        # leave a half-updated mix of records, sensations and feel.
        with body_lock:
            sensations = _cached_sensation_dicts()
            by_zone: Dict[str, Dict[str, Any]] = {}
            for s in sensations:
                z = s.get("zone")
                if z and str(z) not in by_zone:
                    by_zone[str(z)] = s

            hs = None
            try:
                hs = kernel.perception.get("hardware") if kernel.perception is not None else None
            except Exception:
                hs = None
            records = tuple(getattr(hs, "last_records", ()) or ()) if hs is not None else ()
            if not records:
                records = tuple(getattr(kernel, "last_residuals", ()) or ())

            afferent = getattr(kernel, "afferent", None)
            seats: List[Dict[str, Any]] = []
            for r in records:
                site = getattr(r, "site", None)
                if not site:
                    continue  # unseated padding channel (CHANNEL_ABSENT)
                ch = getattr(r, "channel", None)
                device_id = None
                if afferent is not None and hasattr(afferent, "site_holder"):
                    try:
                        device_id = afferent.site_holder(str(site))
                    except Exception:
                        device_id = None
                state = _enum_value(getattr(r, "state", None))
                reason = _enum_value(getattr(r, "reason", None))
                glow = getattr(r, "afterglow", None)
                sens = by_zone.get(str(site))
                tq = str(_enum_value((sens or {}).get("temporal_quality")) or "").lower()
                seats.append(
                    {
                        "seat": str(site),
                        "channel": ch,
                        "device_id": device_id,
                        "raw": getattr(r, "raw_counts", None),
                        "force": getattr(r, "force", None),
                        "intensity": (sens or {}).get("intensity"),
                        "residual": state,
                        "reason": reason,
                        "rest_status": _enum_value(getattr(r, "rest_status", None)),
                        "rest_departure": getattr(r, "rest_departure", None),
                        "clipped": bool(getattr(r, "clipped", False)),
                        "afterglow": glow,
                        "in_sensations": sens is not None,
                        "lingering": tq == "lingering" or (state == "QUIET" and glow is not None),
                        "temporal_quality": tq or None,
                        "description": (sens or {}).get("description"),
                    }
                )

            holder = getattr(app.state, "cortex_holder", None) or {}
            exp = holder.get("last_experience")
            exp = exp if isinstance(exp, dict) else {}
            ap = exp.get("activation_pattern") if isinstance(exp.get("activation_pattern"), dict) else {}
            meta = ap.get("meta") if isinstance(ap.get("meta"), dict) else {}
            core = exp.get("affective_core") if isinstance(exp.get("affective_core"), dict) else {}
            salience = ap.get("salience") if isinstance(ap.get("salience"), dict) else {}
            feel = {
                "source": "sensory_cortex" if exp else None,
                "feel_line": meta.get("feel_line"),
                "source_path": ap.get("source_path"),
                "zones": ap.get("zones") if isinstance(ap.get("zones"), dict) else {},
                "arousal": core.get("arousal"),
                "valence": core.get("valence"),
                "mood": core.get("overall_mood"),
                "dominant": salience.get("dominant_zone"),
                "delta_from_last": exp.get("delta_from_last"),
                "reflex_activity": exp.get("reflex_activity"),
                "salient": [
                    {
                        "zone": s.get("zone"),
                        "intensity": s.get("intensity"),
                        "temporal_quality": str(_enum_value(s.get("temporal_quality")) or "").lower(),
                        "description": s.get("description"),
                    }
                    for s in (exp.get("salient_sensations") or [])
                    if isinstance(s, dict)
                ],
                "cached": bool(exp),
            }
            return {
                "ok": True,
                "ts": datetime.now(timezone.utc).isoformat(),
                "tick": kernel.state.tick if hasattr(kernel, "state") else None,
                "hardware_present": hs is not None,
                "seats": seats,
                "sensations": sensations,
                "feel": feel,
                "background_tick_hz": tick_hz,
                "background_tick_count": tick_state["count"],
            }

    @app.get("/api/v1/cortex/status", tags=["Cortex"])
    def cortex_status_endpoint(
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        with body_lock:
            cortex = getattr(app.state, "cortex", None)
            if cortex is None:
                return {"ok": False, "attached": False}
            try:
                return {"ok": True, "attached": True, "status": cortex.status()}
            except Exception as exc:
                return {"ok": False, "attached": True, "error": str(exc)}

    @app.get("/api/v1/cortex/trend", tags=["Cortex"])
    def cortex_trend_endpoint(
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        with body_lock:
            cortex = getattr(app.state, "cortex", None)
            if cortex is None:
                return {"ok": False, "trend": None}
            return {"ok": True, "trend": cortex.get_trend()}

    @app.post("/api/v1/step", response_model=StepResponse, tags=["Control"])
    def step_endpoint(
        body: StepRequest = StepRequest(),
        _: str = Depends(check_rate_limit),
    ) -> StepResponse:
        """Advance the kernel by one or more ticks. Returns actions taken.

        Each step also drives the shared abstraction layer so that sensations
        originating from (or queried via) the interface are kept live and can
        influence the visualization.
        """
        with body_lock:
            n = body.n
            all_actions: List[Dict[str, Any]] = []
            last_tick = None

            for _ in range(n):
                # Support optional extra stimuli in the request
                extra = None
                if body.extra_stimuli:
                    from ..types import normalize_stimuli

                    extra = normalize_stimuli(list(body.extra_stimuli))

                actions = kernel.step(extra_stimuli=extra)
                all_actions.extend([a.to_dict() for a in actions])
                last_tick = kernel.state.tick if hasattr(kernel, "state") else None

                # Drive abstraction on steps so interface signals keep producing rich sensations
                # that the visualization can reflect.
                try:
                    _drive = app.state._drive_abstraction_and_feed
                    _drive(1)
                except Exception as e:
                    logger.debug("Abstraction drive during step failed (non-fatal): %s", e)

            return StepResponse(actions=all_actions, tick=last_tick)

    # Generic command fallback for maximum compatibility with existing command surface
    @app.post("/api/v1/command", response_model=Dict[str, Any], tags=["Control"])
    def generic_command(
        body: CommandRequest,
        _: str = Depends(check_rate_limit),
    ) -> Dict[str, Any]:
        """Generic command passthrough (for tools already using the dict-based command surface)."""
        with body_lock:
            cmd_dict = body.model_dump(exclude_unset=True)
            result = kernel.command(cmd_dict)
            return result

    # ------------------------------------------------------------------
    # WebSocket (real-time events) - basic version, enhanced in next step
    # ------------------------------------------------------------------

    @app.websocket("/ws/events")
    async def websocket_events(websocket: WebSocket, api_key: Optional[str] = None):
        # Simple auth for WS: query param or header (header harder in some clients)
        # For production, prefer query ?api_key=... or proper subprotocol, but we support header via upgrade.
        provided_key = api_key or websocket.headers.get("x-api-key") or websocket.query_params.get("api_key")

        expected = server_config.api_key
        if not provided_key or provided_key != expected:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid API key")
            return

        await websocket.accept()
        logger.info("WebSocket client connected for events")

        client_queue = await broadcaster.subscribe()

        try:
            # Send hello
            await websocket.send_json(
                EventMessage(type="hello", data={"version": "0.2.0", "msg": "connected to ReflexKernel events"}).model_dump()
            )

            # Background task to forward events from the queue
            async def forwarder():
                while True:
                    try:
                        event = await client_queue.get()
                        await websocket.send_json(event)
                    except Exception:
                        break

            forward_task = asyncio.create_task(forwarder())

            # Listen for client messages (subscriptions, pings, etc.)
            while True:
                try:
                    msg = await websocket.receive_json()
                    # Simple protocol
                    if msg.get("ping"):
                        await websocket.send_json({"type": "pong", "ts": time.time()})
                    elif "subscribe" in msg:
                        # For now we broadcast everything; client can filter
                        await websocket.send_json({"type": "subscribed", "filters": msg["subscribe"]})
                except WebSocketDisconnect:
                    break
                except Exception as e:
                    logger.debug("WS receive error: %s", e)
                    break

            forward_task.cancel()
        except Exception as e:
            logger.warning("WebSocket error: %s", e)
        finally:
            await broadcaster.unsubscribe(client_queue)
            logger.info("WebSocket client disconnected")

    # ------------------------------------------------------------------
    # Health & Meta
    # ------------------------------------------------------------------

    @app.get("/health", tags=["Meta"])
    async def health() -> Dict[str, Any]:
        thread = tick_state.get("thread")
        return {
            "status": "ok",
            "kernel_tick": kernel.state.tick if hasattr(kernel, "state") else -1,
            "background_tick_hz": tick_hz,
            "background_tick_count": tick_state["count"],
            "background_tick_errors": tick_state["errors"],
            "background_tick_alive": bool(thread is not None and thread.is_alive()),
        }

    @app.get("/", tags=["Meta"])
    async def root() -> Dict[str, Any]:
        return {
            "name": "ReflexKernel Remote Interface",
            "version": "0.2.0",
            "docs": "/docs",
            "health": "/health",
            "endpoints": [
                "/api/v1/thought", "/api/v1/reward", "/api/v1/demo/begin", "/api/v1/demo/end",
                "/api/v1/stimulus", "/api/v1/state", "/api/v1/step", "/api/v1/command",
                "/ws/events", "/docs"
            ],
        }

    # ------------------------------------------------------------------
    # Wire kernel events -> broadcaster (powers the WebSocket /ws/events)
    # ------------------------------------------------------------------
    def _kernel_event_to_broadcaster(event_type: str, payload: Dict[str, Any]) -> None:
        try:
            msg = EventMessage(type=event_type, data=payload, ts=time.time()).model_dump()
            # Fire-and-forget into the async broadcaster. Steps can now run off the
            # event loop (threadpool endpoints, background tick), so schedule safely.
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            loop = loop_holder.get("loop")
            if running is not None:
                running.create_task(broadcaster.broadcast(msg))
            elif loop is not None and loop.is_running():
                asyncio.run_coroutine_threadsafe(broadcaster.broadcast(msg), loop)
        except Exception:
            # Never let event forwarding break anything
            pass

    if hasattr(kernel, "add_event_callback"):
        kernel.add_event_callback(_kernel_event_to_broadcaster)

    # Expose for debugging / advanced use
    app.state.broadcaster = broadcaster
    app.state.kernel = kernel
    app.state.server_config = server_config
    app.state.body_lock = body_lock
    app.state.tick_hz = tick_hz
    app.state.tick_state = tick_state

    return app


# ------------------------------------------------------------------
# Convenience runner (used by scripts/server.py)
# ------------------------------------------------------------------

def run_server(
    kernel: Optional[ReflexKernel] = None,
    server_config: Optional[ServerConfig] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    log_level: str = "info",
    tick_hz: Optional[float] = None,
) -> None:
    """Run the server with uvicorn (blocking)."""
    try:
        import uvicorn
    except ImportError as e:
        raise RuntimeError("uvicorn is required for run_server. Install with: pip install -e .[server]") from e

    app = create_app(kernel=kernel, server_config=server_config, tick_hz=tick_hz)

    effective_host = host or (server_config.host if server_config else "127.0.0.1")
    effective_port = port or (server_config.port if server_config else 8000)

    logger.info("Starting ReflexKernel remote server on http://%s:%d", effective_host, effective_port)
    # Saddle owns the live heard memory when launched directly. An existing
    # owner (scripts/server.py or the live Stream B path) keeps its own lifetime.
    owned_heard = None
    heard_module = None
    try:
        from HIAgent.memory import heard_conversations as heard_module

        if (
            heard_module._DEFAULT_STORE is None
            or not heard_module._DEFAULT_STORE.advance_awake_clock
        ) and heard_module.default_heard_conversations_path().exists():
            candidate = heard_module.open_owned_heard_conversation_store()
            if candidate.advance_awake_clock:
                owned_heard = candidate
                owned_heard.start_pruning(keep_until_exit=True)
    except Exception:
        logger.exception("Heard-conversation memory startup failed")
    try:
        uvicorn.run(
            app,
            host=effective_host,
            port=effective_port,
            log_level=log_level,
            access_log=True,
        )
    finally:
        if owned_heard is not None and heard_module is not None:
            try:
                if heard_module._DEFAULT_STORE is owned_heard:
                    heard_module.close_default_heard_conversation_store()
            except Exception:
                logger.exception("Heard-conversation memory shutdown failed")


__all__ = ["create_app", "run_server", "EventBroadcaster", "SimpleRateLimiter"]
