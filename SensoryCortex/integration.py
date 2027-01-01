"""
Integration helpers between Sensory Cortex and ReflexKernel / Saddle.

Soft dependencies: functions degrade gracefully if RK or network libs missing.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

# Ensure repo root importable when loaded from ReflexKernel tree
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def try_create_cortex(
    mode: str = "embedded",
    bind_api: Any = None,
) -> Optional[Any]:
    """Create a SensoryCortex instance; return None if package unavailable."""
    try:
        from SensoryCortex import SensoryCortex, load_config
    except ImportError:
        return None
    cfg = load_config()
    d = cfg.model_dump() if hasattr(cfg, "model_dump") else cfg.dict()
    d.setdefault("interface", {})["mode"] = mode
    cortex = SensoryCortex(config=d, mode=mode)
    if bind_api is not None:
        cortex.bind_reflex(bind_api)
    return cortex


def feed_cortex_from_kernel(
    cortex: Any,
    kernel: Any,
    *,
    body_state: Optional[Dict[str, Any]] = None,
    sensations: Optional[List[Any]] = None,
    respect_gate: bool = True,
    force: bool = False,
) -> Optional[Any]:
    """Package live kernel state into a SensoryUpdate (or None if gated)."""
    if cortex is None:
        return None
    try:
        from SensoryCortex.adapters import from_kernel
    except ImportError:
        return None
    coherent = from_kernel(
        kernel,
        sensations=sensations,
        body_state=body_state,
    )
    try:
        return cortex.process_coherent_input(
            coherent, respect_gate=respect_gate, force=force
        )
    except Exception:
        return None


def experience_to_dict(update: Any, *, attach_auditory: bool = True) -> Optional[Dict[str, Any]]:
    """Experience dict. attach_auditory=False (recall of past updates) never
    drains the live ear, takes cues, or stamps the live heard line."""
    if update is None:
        return None
    if hasattr(update, "model_dump"):
        exp = update.model_dump(mode="json")
    elif hasattr(update, "dict"):
        exp = update.dict()
    else:
        return None
    if not attach_auditory:
        return exp
    return _attach_auditory(exp)


# Placeholder, for Bob to set: maximum number of auditory items kept for recall.
# The default matches Stream A's existing deque, STREAM_A_LOG_HOPS = 6000 in
# reflexkernel.perception.auditory_hop_tee. It introduces no new number.
AUDITORY_RECALL_MAX_ITEMS: int = 6000

# Recall ring buffer for auditory items the policy chose to keep. Separate from
# SensoryUpdate memory and from the Sensation schema. When full, the oldest item
# is dropped. Hops and gaps share the same slots; gaps have no special retention.
_AUDITORY_RECALL: Deque[Dict[str, Any]] = deque(maxlen=AUDITORY_RECALL_MAX_ITEMS)
_AUDITORY_HELD: List[Dict[str, Any]] = []
_AUDITORY_LOCK = threading.Lock()


def auditory_recall() -> List[Dict[str, Any]]:
    with _AUDITORY_LOCK:
        return [dict(item) for item in _AUDITORY_RECALL]


def reset_auditory_recall() -> None:
    with _AUDITORY_LOCK:
        _AUDITORY_RECALL.clear()


def _configured_mind_policy() -> str:
    """Policy name from the ReflexKernel config loaded in this process."""
    try:
        from reflexkernel.config import loaded_auditory_mind_policy
        return str(loaded_auditory_mind_policy() or "pass_through")
    except Exception:
        return "pass_through"


def _attach_auditory(exp: Dict[str, Any]) -> Dict[str, Any]:
    """Add auditory items beside touch. No-op when the live ears are not running."""
    try:
        from reflexkernel.perception.live_auditory_path import active_live_auditory_path
    except Exception:
        return exp
    path = active_live_auditory_path()
    if path is None:
        from SensoryCortex.heard import reset_heard_state

        reset_heard_state()
        from SensoryCortex.heard import clear_pending_delivery

        clear_pending_delivery()
        return exp
    from SensoryCortex.auditory_mind_policy import auditory_mind_policy

    items = path.drain_mind_items()
    policy_name = _configured_mind_policy()
    decision = auditory_mind_policy(policy_name).decide(items)
    global _AUDITORY_HELD
    with _AUDITORY_LOCK:
        _AUDITORY_RECALL.extend(decision.kept)
        if items:
            _AUDITORY_HELD = list(decision.held)
        held = list(_AUDITORY_HELD)
    exp = dict(exp)
    exp["auditory"] = {
        "modality": "auditory",
        "policy": policy_name,
        "held": held,
    }
    # H-ao (a) / H-ap (b): heard line beside touch, and onset cues into delta.
    from SensoryCortex.heard import add_cues_to_delta, current_heard_line, observe_auditory

    cues = observe_auditory(items)
    if cues:
        from SensoryCortex.heard import hold_cues_for_delivery

        hold_cues_for_delivery(cues)
    line = current_heard_line()
    if line is not None:
        exp["auditory"]["heard_line"] = line

    # Stream B speech content (H-q / H-r / H-s): drain hardware-only results,
    # store decoded utterances in the riding mind's HeardConversationStore, and
    # hold new words / decoder_fault items for deliver-once HI delivery.
    _ingest_stream_b(path, items)
    return exp


def _ingest_stream_b(path: Any, stream_a_items: List[Dict[str, Any]]) -> None:
    from SensoryCortex.heard import hold_speech_for_delivery

    has_gap = any(item.get("kind") == "gap" for item in stream_a_items)
    sb_results: List[Dict[str, Any]] = []
    if hasattr(path, "drain_stream_b_results"):
        try:
            sb_results = list(path.drain_stream_b_results() or [])
        except Exception:
            sb_results = []
    if not has_gap and not sb_results:
        return

    store = None
    try:
        from HIAgent.memory.heard_conversations import default_heard_conversation_store

        store = default_heard_conversation_store()
    except Exception:
        store = None

    if has_gap and store is not None:
        store.close_on_gap()

    deliver: List[Dict[str, Any]] = []
    for item in sb_results:
        if item.get("provenance") != "hardware":
            continue
        status = item.get("status")
        if status == "gap_interrupted":
            if store is not None:
                store.close_on_gap()
            continue
        if status == "words" and item.get("text"):
            conv_id = None
            if store is not None:
                conv = store.record_utterance(
                    str(item["text"]),
                    hop_start=item.get("hop_start"),
                    hop_end=item.get("hop_end"),
                    t_start=item.get("t_start"),
                    t_end=item.get("t_end"),
                    source_path=str(item.get("source_path") or "hw:ics43434_stereo"),
                    speaker=item.get("speaker"),
                    sound_label=item.get("sound_label"),
                )
                conv_id = conv.id
            rec = dict(item)
            if conv_id is not None:
                rec["conversation_id"] = conv_id
            deliver.append(rec)
        elif status == "decoder_fault":
            deliver.append(dict(item))

    if deliver:
        hold_speech_for_delivery(deliver)


def deliver_auditory_cues(exp: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """HI-facing feel read: attach waiting onset cues and heard words once.

    Returns a copy when cues or heard words are attached, so a cached
    experience never keeps them and repeats them.
    """
    from SensoryCortex.heard import (
        add_cues_to_delta,
        deliver_pending_cues,
        deliver_pending_speech,
    )

    if not isinstance(exp, dict):
        return exp  # nothing to deliver on; keep cues/speech for the next real read
    cues = deliver_pending_cues()
    speech = deliver_pending_speech()
    if not cues and not speech:
        return exp
    out = dict(exp)
    if cues:
        out["delta_from_last"] = add_cues_to_delta(out.get("delta_from_last"), cues)
    if speech:
        aud = dict(out.get("auditory") or {"modality": "auditory"})
        aud["heard_words"] = speech
        out["auditory"] = aud
    return out


class SaddleEventConsumer:
    """
    Service-mode background client: listen to Saddle ``/ws/events`` and
    optionally poll ``/api/v1/state``, feeding Sensory Cortex.

    Runs in a daemon thread. Requires ``websockets`` or stdlib is not enough
    for WS easily — use urllib for poll fallback + optional websockets.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8765",
        api_key: str = "reflexkernel-dev",
        cortex: Any = None,
        poll_interval: float = 0.5,
        use_websocket: bool = True,
        on_experience: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.cortex = cortex or try_create_cortex(mode="service")
        self.poll_interval = poll_interval
        self.use_websocket = use_websocket
        self.on_experience = on_experience
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_experience: Optional[Dict[str, Any]] = None
        self._lock = threading.Lock()

    @property
    def last_experience(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._last_experience

    def start(self) -> "SaddleEventConsumer":
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="saddle-cortex-consumer", daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _headers(self) -> Dict[str, str]:
        return {"X-API-Key": self.api_key, "Accept": "application/json"}

    def _run(self) -> None:
        # Prefer poll loop (robust on Windows without extra deps).
        # Optional websocket upgrade if library present and use_websocket.
        if self.use_websocket:
            try:
                self._run_websocket()
                return
            except Exception:
                pass
        self._run_poll()

    def _run_poll(self) -> None:
        try:
            from urllib.request import Request, urlopen
        except ImportError:
            return
        url = f"{self.base_url}/api/v1/state?detail_level=normal"
        while not self._stop.is_set():
            try:
                req = Request(url, headers=self._headers())
                with urlopen(req, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self._ingest_state_payload(payload)
            except Exception:
                pass
            self._stop.wait(self.poll_interval)

    def _run_websocket(self) -> None:
        """Optional websockets-based path; falls back by raising."""
        import asyncio

        try:
            import websockets  # type: ignore
        except ImportError as exc:
            raise RuntimeError("websockets not installed") from exc

        ws_base = self.base_url.replace("https://", "wss://").replace(
            "http://", "ws://"
        )
        # Default saddle path is often /ws/events
        uri = f"{ws_base}/ws/events?api_key={self.api_key}"

        async def _loop():
            async with websockets.connect(uri) as ws:
                while not self._stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    data = msg.get("data") if isinstance(msg, dict) else None
                    if isinstance(data, dict) and (
                        "sensations" in data or "context" in data or "tick" in data
                    ):
                        self._ingest_state_payload(data)
                    elif isinstance(msg, dict) and msg.get("type") == "state":
                        self._ingest_state_payload(msg.get("data") or {})

        asyncio.run(_loop())

    def _ingest_state_payload(self, payload: Dict[str, Any]) -> None:
        if self.cortex is None or not isinstance(payload, dict):
            return
        try:
            from SensoryCortex.adapters import from_state_payload
        except ImportError:
            return
        coherent = from_state_payload(payload)
        update = self.cortex.process_coherent_input(
            coherent, respect_gate=True, force=False
        )
        if update is None:
            return
        exp = experience_to_dict(update)
        if exp is None:
            return
        with self._lock:
            self._last_experience = exp
        if self.on_experience:
            try:
                self.on_experience(exp)
            except Exception:
                pass
