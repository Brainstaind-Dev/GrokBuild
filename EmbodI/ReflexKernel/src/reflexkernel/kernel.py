"""
ReflexKernel — main orchestrator.

Responsibilities:
- Owns the tick loop (synchronous, deterministic for v1)
- Coordinates Perception → Bridge → ReflexCore → Learner → Output
- Provides the public surface used by Interface adapters and higher intelligence:
    inject_thought_seed, reward, begin_demo / end_demo, step, get_state, etc.
- Gracefully degrades when optional components are missing.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import ReflexKernelConfig, load_config
from .logging import (
    get_logger,
    log_afferent,
    log_fusion,
    log_kernel_tick,
    log_reflex_fire,
    log_reward,
    log_stimulus,
)
from .types import (
    AffectiveContext,
    DemonstrationStep,
    Modality,
    ReflexAction,
    ReflexTrace,
    RewardSignal,
    Stimulus,
    StimulusBatch,
)


@dataclass
class KernelState:
    """Lightweight observable snapshot for interfaces."""
    tick: int = 0
    last_context: Optional[Dict[str, Any]] = None
    last_actions: List[Dict[str, Any]] = field(default_factory=list)
    last_traces: List[Dict[str, Any]] = field(default_factory=list)
    demo_active: bool = False
    demo_name: Optional[str] = None


class ReflexKernel:
    """
    The central ReflexKernel instance.

    Usage (programmatic):
        kernel = ReflexKernel.from_config_path("configs/sim_only.yaml")
        kernel.start()
        for _ in range(120):
            actions = kernel.step()
            ...
        kernel.stop()
    """

    def __init__(self, config: Optional[ReflexKernelConfig] = None) -> None:
        self.cfg = config or load_config()
        self.logger = get_logger("reflexkernel", level=self.cfg.kernel.log_level)

        self.state = KernelState()
        self._running = False
        self._last_tick_time = 0.0
        self._last_sensations: List[Any] = []  # set by interface when driving abstraction from Saddle inputs
        self._last_abstraction: Any = None  # last AbstractionOutput (One-Body cache)
        # Residual carry lane: this tick's honest per-channel records, carried and never read here.
        self.last_residuals: Tuple[Any, ...] = ()
        self._tick_listeners: List[Callable[[int, Tuple[Any, ...]], None]] = []

        # Layers (populated in _init_layers)
        self.perception: Any = None
        self.afferent: Any = None
        self.bridge: Any = None
        self.reflex_core: Any = None
        self.learner: Any = None
        self.output: Any = None

        # Demo recording
        self._current_demo: List[DemonstrationStep] = []
        self._demo_name: Optional[str] = None

        # Lightweight event system for remote interfaces (WebSocket, etc.)
        # Callbacks receive (event_type: str, payload: dict)
        self._event_callbacks: List[Callable[[str, Dict[str, Any]], None]] = []

        self._init_layers()
        self.logger.info("ReflexKernel initialized (tick_rate=%d Hz)", self.cfg.kernel.tick_rate_hz)

    @classmethod
    def from_config_path(cls, path: str | Path, overrides: Optional[Dict[str, Any]] = None) -> "ReflexKernel":
        cfg = load_config(path, overrides=overrides)
        return cls(config=cfg)

    def _init_layers(self) -> None:
        """Wire all layers. Import lazily so missing optionals do not break core."""
        # --- Perception ---
        from .perception.base import SensorRegistry
        from .perception.simulation import SimulationSensor

        registry = SensorRegistry()
        sim_sensor = SimulationSensor(self.cfg.perception.simulation)
        registry.register("simulation", sim_sensor)

        # Vision / Audio will be registered only if enabled and importable (see perception/__init__ later)
        try:
            if "vision" in self.cfg.perception.enabled_sensors:
                from .perception.vision import VisionSensor  # type: ignore

                registry.register("vision", VisionSensor(self.cfg.perception.vision))
                self.logger.info("Vision sensor registered")
        except Exception as e:
            self.logger.warning("Vision sensor unavailable: %s", e)

        # H-ah: legacy AudioSensor is no longer registered on the kernel. Its second
        # __init__ made it inert, and the ICS-43434 ears are identity/topology only on
        # AfferentBus (organ_class="auditory"); sound itself stays on the auditory bank path.
        # The class remains importable from reflexkernel.perception.audio for older callers.

        # Tick-Door A: HardwareSensor on the tick (fail_open).
        # Pad-Read B: bind HardwareSensorReader; connect is honest (ACK or stay disconnected).
        try:
            hw_cfg = getattr(self.cfg.perception, "hardware", None)
            hw_enabled = bool(hw_cfg and getattr(hw_cfg, "enabled", False))
            if hw_enabled or "hardware" in self.cfg.perception.enabled_sensors:
                from .abstraction.hardware import HardwareSensorReader
                from .perception.hardware_sensor import HardwareSensor

                hw_dict = (
                    hw_cfg.model_dump()
                    if hw_cfg is not None and hasattr(hw_cfg, "model_dump")
                    else {"fail_open": True, "fsr_threshold": 0.0}
                )
                hs = HardwareSensor(hw_dict)
                reader = HardwareSensorReader(hw_dict)
                # No I2C at kernel boot. connect() with no bus opens the real ADS1115 whenever
                # smbus2 is importable, so a dry/fixture config on the Pi would probe the chip.
                # The boot reader stays disconnected; live I2C is opened only by an explicit live
                # binder (scripts/live_hardware.bind_live_hardware, or the --live branch of the
                # touch-to-mind script), which connects and seats its own reader.
                hs.bind_backend(reader)
                self._hardware_reader = reader
                _max_sens = max(3, int(hw_dict.get("fsr_channels", 1) or 1))
                hs.bind_feel_cache(
                    lambda sens, _n=_max_sens: self.set_last_sensations(sens, max_count=_n)
                )
                registry.register("hardware", hs)
                self.logger.info(
                    "HardwareSensor registered (Tick-Door + Pad-Read, fail_open=%s, reader_connected=%s)",
                    hw_dict.get("fail_open", True),
                    reader.connected,
                )
        except Exception as e:
            self.logger.warning("HardwareSensor unavailable: %s", e)

        self.perception = registry

        # D0: AfferentBus topology. Not a Sensor. Never Stimulus.
        self.afferent = None
        try:
            aff_cfg = getattr(self.cfg.perception, "afferent", None)
            if aff_cfg is None or bool(getattr(aff_cfg, "enabled", True)):
                from .logging import log_afferent as _log_aff
                from .perception.afferent_bus import AfferentBus

                map_path = getattr(aff_cfg, "map_path", None) if aff_cfg else None
                if not map_path:
                    map_path = (
                        Path(__file__).resolve().parents[2] / "configs" / "afferent_map.yaml"
                    )
                fail_open = True if aff_cfg is None else bool(getattr(aff_cfg, "fail_open", True))

                def _sink(ev):
                    _log_aff(self.logger, ev)

                poll_interval_s = (
                    5.0 if aff_cfg is None else float(getattr(aff_cfg, "poll_interval_s", 5.0))
                )
                allow_fixture = (
                    False if aff_cfg is None else bool(getattr(aff_cfg, "allow_fixture_fallback", False))
                )
                held_out = [] if aff_cfg is None else list(getattr(aff_cfg, "held_out_sites", []) or [])
                self.afferent = AfferentBus(
                    map_path=map_path,
                    fail_open=fail_open,
                    log=_sink,
                    poll_interval_s=poll_interval_s,
                    allow_fixture_fallback=allow_fixture,
                    held_out_sites=held_out,
                )
                # H-af: bind the kernel's own reader as the live pad reader, but only when it
                # actually connected to a chip. A reader that never ACKed is not live flesh,
                # and dry/fixture configs keep their explicit opt-in path.
                live_reader = getattr(self, "_hardware_reader", None)
                if live_reader is not None and bool(getattr(live_reader, "connected", False)):
                    self.afferent.bind_live_reader("hardware_pad", live_reader)
                self.logger.info(
                    "AfferentBus D0 attached (map=%s, fail_open=%s, not a Sensor)",
                    map_path,
                    fail_open,
                )
        except Exception as e:
            self.logger.warning("AfferentBus unavailable (fail_open): %s", e)
            self.afferent = None

        # --- Bridge ---
        from .bridge.thought_bridge import ThoughtBridge

        self.bridge = ThoughtBridge(self.cfg.bridge, logger=self.logger)

        # --- Reflex Core ---
        from .reflex.core import ReflexCore

        self.reflex_core = ReflexCore(self.cfg.reflex, logger=self.logger)

        # --- Learner ---
        from .learner.base import Learner

        self.learner = Learner(self.cfg.learner, logger=self.logger)

        # --- Output / Actuation ---
        from .output.actuation import ActuationHub
        from .output.logger import StructuredLogger

        self.output = {
            "actuation": ActuationHub(self.cfg.output),
            "structured_log": StructuredLogger(self.cfg.output, self.logger),
        }

        # Visualization (optional)
        if self.cfg.output.visualization == "pygame":
            try:
                from .output.visualizer import PygameVisualizer  # type: ignore

                self.output["visualizer"] = PygameVisualizer(self.cfg.output.avatar, self.logger)
                self.logger.info("Pygame visualizer enabled")
            except Exception as e:
                self.logger.warning("Pygame visualizer unavailable (%s). Falling back to text logs.", e)
                self.output["visualizer"] = None
        elif self.cfg.output.visualization == "text":
            self.output["visualizer"] = None  # text is handled via logger

        # Give learner access to reflex registry for modulation (future)
        self.learner.attach_reflex_core(self.reflex_core)

    # ------------------------------------------------------------------
    # Public control surface (used by higher intelligence & interfaces)
    # ------------------------------------------------------------------

    def _apply_afferent_wrap(self) -> None:
        """PR1+: wrap existing HardwareSensor via AfferentBus. Afterglow stays on the seat. No twin."""
        hs = self.perception.get("hardware") if self.perception is not None else None
        bus = self.afferent
        if hs is None or bus is None:
            return
        sites = list(getattr(hs, "sites", ("torso_front",)) or ("torso_front",))
        owned = any(bool(bus.site_map_owned(s)) for s in sites)
        if hasattr(hs, "set_map_owned"):
            hs.set_map_owned(owned)
        wrapped = bus.wrap_reader("hardware_pad") if hasattr(bus, "wrap_reader") else None
        if wrapped is not None:
            hs.bind_backend(wrapped)
        elif owned:
            hs.bind_backend(None)
        # H-ag: per-site holdout / not-ready lanes. Only sites the map owns are gated here;
        # an unmapped seat keeps its legacy behavior. One held-out pad never unbinds the rest.
        if hasattr(hs, "set_held_out_sites"):
            held: List[str] = []
            if owned and hasattr(bus, "site_readiness"):
                for site in sites:
                    if not bus.site_map_owned(site):
                        continue
                    r = bus.site_readiness(site)
                    if r.get("held_out") or (wrapped is not None and not r.get("ready")):
                        held.append(site)
            hs.set_held_out_sites(held)

    def start(self) -> None:
        """Start background elements (sensors that need threads, viz, etc.)."""
        self._running = True
        self.perception.start_all()
        if viz := self.output.get("visualizer"):
            viz.start()
        self.logger.info("ReflexKernel started")

    def stop(self) -> None:
        self._running = False
        self.perception.stop_all()
        if viz := self.output.get("visualizer"):
            viz.stop()
        self.logger.info("ReflexKernel stopped")

    def step(self, extra_stimuli: Optional[StimulusBatch] = None) -> List[ReflexAction]:
        """
        Single tick of the kernel.

        Returns the batch of ReflexActions that were commanded this tick.
        """
        tick_start = time.perf_counter()
        self.state.tick += 1

        # D0 topology poll — identity only, never mixed into stimuli
        if self.afferent is not None:
            try:
                self.afferent.poll()
                self._apply_afferent_wrap()
            except Exception as e:
                self.logger.debug("AfferentBus poll failed (fail_open): %s", e)

        # 1. Collect real + injected stimuli
        stimuli: StimulusBatch = self.perception.collect_all()
        take = getattr(self.perception, "take_records", None)
        residuals: Tuple[Any, ...] = take() if callable(take) else ()

        # Normalize extra_stimuli (abstraction to_stimuli() → dicts; API → Stimulus).
        from .types import normalize_stimuli

        if extra_stimuli:
            stimuli.extend(normalize_stimuli(list(extra_stimuli)))

        for s in stimuli:
            log_stimulus(self.logger, s)

        # 2. Bridge: thought seeds (injected earlier) + stimuli → AffectiveContext
        context = self.bridge.fuse(stimuli)
        log_fusion(self.logger, context, len(stimuli), len(context.active_patterns))

        # 3. Reflex core (fast path)
        actions, traces = self.reflex_core.react(stimuli, context)
        for t in traces:
            log_reflex_fire(self.logger, t)
            self._emit("reflex_trace", t.to_dict())

        # 4. Learner observes everything (for future imitation / RL)
        self.learner.observe(stimuli, context, actions, traces)

        # If a demo is active, record the step
        if self._current_demo is not None and self.state.demo_active:
            step = DemonstrationStep(
                stimuli=stimuli,
                context=context,
                teacher_action=actions[0] if actions else None,
                outcome={},
            )
            self._current_demo.append(step)

        # 5. Apply to actuators + visualization
        self.output["actuation"].apply(actions)
        if viz := self.output.get("visualizer"):
            # Prepare data for the visualizer (thread-safe update of cache).
            # Actual drawing happens on the main thread (either inside this step for demo,
            # or via the pump_events loop when server is in bg thread).
            sens = getattr(self, "_last_sensations", None) or []
            if hasattr(viz, "prepare_render"):
                viz.prepare_render(context, actions, traces, stimuli, sens)
            else:
                # Fallback for older visualizers
                viz.render(context, actions, traces, stimuli, sensations=sens)

        self.output["structured_log"].log_tick(self.state.tick, context, actions, traces)

        # Update observable state
        self.state.last_context = context.to_dict()
        self.state.last_actions = [a.to_dict() for a in actions]
        self.state.last_traces = [t.to_dict() for t in traces]

        self._emit("state", self.get_state())

        log_kernel_tick(self.logger, self.state.tick, len(actions), context)

        # Residual carry: hand this tick's records downstream, same thread, same tick.
        self.last_residuals = residuals
        for listener in list(self._tick_listeners):
            try:
                listener(self.state.tick, residuals)
            except Exception as e:
                self.logger.warning("tick listener failed (records still carried): %s", e)

        # Simple rate limiting
        target_dt = 1.0 / max(1, self.cfg.kernel.tick_rate_hz)
        elapsed = time.perf_counter() - tick_start
        if elapsed < target_dt:
            time.sleep(target_dt - elapsed)

        return actions

    # -----------------------------
    # Higher-intelligence API
    # -----------------------------

    def inject_thought_seed(self, seed: Dict[str, Any]) -> None:
        """
        Inject an affective "thought" from the higher intelligence.

        Accepted keys (best effort):
            emotion, intensity, valence, arousal, dominance, patterns, text, ...
        """
        self.bridge.inject_seed(seed)
        self.logger.debug("Thought seed injected: %s", seed)

    def send_reward(self, value: float, reason: str = "", window_steps: int = 1) -> None:
        reward = RewardSignal(value=value, reason=reason, window_steps=window_steps)
        log_reward(self.logger, reward)
        self.learner.receive_reward(reward)
        self._emit("reward", reward.to_dict())

    def begin_demonstration(self, name: str) -> None:
        if self.state.demo_active:
            self.end_demonstration()
        self.state.demo_active = True
        self.state.demo_name = name
        self._demo_name = name
        self._current_demo = []
        self.logger.info("Demonstration recording started: '%s'", name)
        self._emit("learner_update", {"event": "demo_begin", "name": name})

    def end_demonstration(self, outcome: Optional[Dict[str, Any]] = None) -> Optional[str]:
        if not self.state.demo_active:
            return None
        name = self._demo_name or "unnamed"
        steps = self._current_demo
        self.learner.ingest_demonstration(name, steps, outcome or {})
        self.state.demo_active = False
        self.state.demo_name = None
        self._current_demo = []
        self._demo_name = None
        self.logger.info("Demonstration '%s' ended (%d steps). Learner ingested.", name, len(steps))
        self._emit("learner_update", {"event": "demo_end", "name": name, "steps": len(steps)})
        return name

    def get_state(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot suitable for interfaces."""
        return {
            "tick": self.state.tick,
            "running": self._running,
            "context": self.state.last_context,
            "last_actions": self.state.last_actions,
            "last_traces": self.state.last_traces,
            "demo_active": self.state.demo_active,
            "demo_name": self.state.demo_name,
        }

    def add_tick_listener(self, listener: Callable[[int, Tuple[Any, ...]], None]) -> None:
        """Downstream layers (e.g. Coherence) receive (tick, residuals) synchronously at the end of step()."""
        self._tick_listeners.append(listener)

    def get_last_sensations(self) -> List[Any]:
        """Public accessor for the most recent coherent sensations (HI/Saddle path).

        Populated by the Saddle drive loop, demo abstraction path, or
        ``set_last_sensations``. Prefer this over reading ``_last_sensations``.
        """
        return list(getattr(self, "_last_sensations", None) or [])

    def set_last_sensations(self, sensations: List[Any], max_count: int = 3) -> None:
        """Cache coherent sensations for viz / Sensory Cortex / HI consumers."""
        try:
            max_n = max(0, int(max_count))
        except (TypeError, ValueError):
            max_n = 3
        self._last_sensations = list(sensations or [])[:max_n]

    def set_last_abstraction(self, out: Any) -> None:
        """One-Body: cache last AbstractionOutput so polls do not mint a twin sim."""
        self._last_abstraction = out

    def get_last_abstraction(self) -> Any:
        return getattr(self, "_last_abstraction", None)

    # ------------------------------------------------------------------
    # Lightweight event emission for remote interfaces (WebSocket etc.)
    # These are intentionally private-ish and non-breaking.
    # ------------------------------------------------------------------

    def add_event_callback(self, callback: Callable[[str, Dict[str, Any]], None]) -> None:
        """Register a callback for internal events (used by the server layer)."""
        if callback not in self._event_callbacks:
            self._event_callbacks.append(callback)

    def _emit(self, event_type: str, payload: Dict[str, Any]) -> None:
        """Emit an event to all registered callbacks. Never raises."""
        for cb in list(self._event_callbacks):
            try:
                cb(event_type, dict(payload))  # copy to be safe
            except Exception:
                # Events must never break the kernel
                pass

    def command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """
        Generic command entrypoint (used by stdio / WS adapters).

        Supported commands (extensible):
            {"cmd": "reward", "value": 0.7, "reason": "..."}
            {"cmd": "thought_seed", ...}
            {"cmd": "begin_demo", "name": "foo"}
            {"cmd": "end_demo"}
            {"cmd": "get_state"}
            {"cmd": "inject_stimulus", "stimulus": {...}}
        """
        c = cmd.get("cmd") or cmd.get("type")
        if c in ("thought_seed", "inject_seed"):
            self.inject_thought_seed(cmd)
            return {"ok": True}
        if c == "reward":
            self.send_reward(
                float(cmd.get("value", 0.0)),
                cmd.get("reason", ""),
                int(cmd.get("window_steps", 1)),
            )
            return {"ok": True}
        if c == "begin_demo":
            name = cmd.get("name") or cmd.get("behavior") or "demo"
            self.begin_demonstration(str(name))
            return {"ok": True, "demo": name}
        if c == "end_demo":
            name = self.end_demonstration(cmd.get("outcome"))
            return {"ok": True, "ended": name}
        if c == "get_state":
            return self.get_state()
        if c == "inject_stimulus":
            stim = Stimulus.from_dict(cmd.get("stimulus", {}))
            self.step(extra_stimuli=[stim])
            return {"ok": True}
        if c == "stop":
            self.stop()