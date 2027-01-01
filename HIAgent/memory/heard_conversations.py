"""Riding mind memory for heard conversations (Stream B).

Stored unit: HeardConversation, made of ordered HeardUtterance phrases (or
occasionally a single word). Individual words are never stored as separate units.

Grouping (confirmed by Bob, 2026-12-31):
  - A conversation ends after more than AUDITORY_CONVERSATION_PAUSE_S of quiet
    (reuses the PR #27 constant from SensoryCortex.heard; no new number).
  - Any gap (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, EAR_OPENED, gap_interrupted)
    also ends the open conversation so nothing is stitched across a gap (H-r).

Depreciation / fade (Bob's ruling, 2026-12-31):
  - HEARD_CONVERSATIONS_FADE_S = 7 days (Bob's number).
  - Significant conversations (and significant kept spans) never fade.
  - Faded conversations are actually removed from memory and disk (text gone,
    no shadow copy).
  - HEARD_CONVERSATIONS_RECALL_RESETS_FADE = True (confirmed by Bob,
    2026-12-31): recalling a conversation resets its fade timer.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from SensoryCortex.heard import AUDITORY_CONVERSATION_PAUSE_S, HOP_SECONDS

# Bob's number (2026-12-31): 7 days without will to remember -> conversation fades away.
HEARD_CONVERSATIONS_FADE_S: float = 7.0 * 24.0 * 60.0 * 60.0

# Confirmed by Bob, 2026-12-31:
# actively recalling a conversation resets its fade timer.
HEARD_CONVERSATIONS_RECALL_RESETS_FADE: bool = True

# PLACEHOLDER, for Bob to tune: how often the memory timer removes faded
# conversations from disk. Housekeeping interval only; the fade itself is
# HEARD_CONVERSATIONS_FADE_S.
HEARD_CONVERSATIONS_PRUNE_INTERVAL_S: float = 3600.0

_LOG = logging.getLogger(__name__)

ENV_HEARD_CONVERSATIONS_PATH = "EMBODI_HEARD_CONVERSATIONS_PATH"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def default_heard_conversations_path() -> Path:
    env = os.environ.get(ENV_HEARD_CONVERSATIONS_PATH)
    return Path(env) if env else _REPO_ROOT / "data" / "hi_memory" / "heard_conversations.json"


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()


@dataclass
class HeardUtterance:
    """One decoded phrase (or single word) inside a HeardConversation."""

    index: int
    text: str
    heard_at: float
    hop_start: Optional[int] = None
    hop_end: Optional[int] = None
    t_start: Optional[float] = None
    t_end: Optional[float] = None
    source_path: str = "hw:ics43434_stereo"
    speaker: Optional[str] = None
    sound_label: Optional[Dict[str, Any]] = None
    session_id: Optional[str] = None
    quiet_hops: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "heard_at": self.heard_at,
            "heard_at_utc": _iso_utc(self.heard_at),
            "hop_start": self.hop_start,
            "hop_end": self.hop_end,
            "t_start": self.t_start,
            "t_end": self.t_end,
            "source_path": self.source_path,
            "speaker": self.speaker,
            "sound_label": dict(self.sound_label) if isinstance(self.sound_label, dict) else None,
            "session_id": self.session_id,
            "quiet_hops": self.quiet_hops,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HeardUtterance":
        return cls(
            index=int(data["index"]),
            text=str(data["text"]),
            heard_at=float(data["heard_at"]),
            hop_start=data.get("hop_start"),
            hop_end=data.get("hop_end"),
            t_start=data.get("t_start"),
            t_end=data.get("t_end"),
            source_path=str(data.get("source_path") or "hw:ics43434_stereo"),
            speaker=data.get("speaker"),
            sound_label=data.get("sound_label"),
            session_id=data.get("session_id"),
            quiet_hops=data.get("quiet_hops"),
        )


@dataclass
class HeardConversation:
    """A conversation (or significant kept span) in the riding mind's memory."""

    id: str
    utterances: List[HeardUtterance] = field(default_factory=list)
    started_at: float = 0.0
    ended_at: float = 0.0
    last_touched_at: float = 0.0
    closed: bool = False
    significant: bool = False
    significance_why: Optional[str] = None
    parent_conversation_id: Optional[str] = None
    utterance_range: Optional[Tuple[int, int]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "utterances": [u.to_dict() for u in self.utterances],
            "started_at": self.started_at,
            "started_at_utc": _iso_utc(self.started_at),
            "ended_at": self.ended_at,
            "ended_at_utc": _iso_utc(self.ended_at),
            "last_touched_at": self.last_touched_at,
            "last_touched_at_utc": _iso_utc(self.last_touched_at),
            "closed": self.closed,
            "significant": self.significant,
            "significance_why": self.significance_why,
            "parent_conversation_id": self.parent_conversation_id,
            "utterance_range": list(self.utterance_range) if self.utterance_range is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HeardConversation":
        rng = data.get("utterance_range")
        parsed_rng: Optional[Tuple[int, int]] = None
        if isinstance(rng, (list, tuple)) and len(rng) == 2:
            parsed_rng = (int(rng[0]), int(rng[1]))
        return cls(
            id=str(data["id"]),
            utterances=[HeardUtterance.from_dict(u) for u in (data.get("utterances") or [])],
            started_at=float(data["started_at"]),
            ended_at=float(data["ended_at"]),
            last_touched_at=float(data["last_touched_at"]),
            closed=bool(data.get("closed", False)),
            significant=bool(data.get("significant", False)),
            significance_why=data.get("significance_why"),
            parent_conversation_id=data.get("parent_conversation_id"),
            utterance_range=parsed_rng,
        )


class HeardConversationStore:
    """Persistent riding-mind store for HeardConversations with deterministic fade."""

    def __init__(
        self,
        path: Optional[str | Path] = None,
        *,
        clock: Callable[[], float] = time.time,
        fade_s: float = HEARD_CONVERSATIONS_FADE_S,
        pause_s: Optional[float] = None,
        recall_resets_fade: Optional[bool] = None,
        monotonic_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.path = Path(path) if path is not None else default_heard_conversations_path()
        self._clock = clock
        self._monotonic = monotonic_clock if monotonic_clock is not None else time.monotonic
        self._fade_s = float(fade_s)
        self._pause_s = float(pause_s) if pause_s is not None else None
        self._recall_resets_fade = recall_resets_fade
        self._lock = threading.Lock()
        self._conversations: List[HeardConversation] = []
        # Wall time is persisted. Within this process, age advances only with
        # the monotonic clock, so a backward wall-clock step cannot freeze fading.
        self._age_anchors: Dict[str, Tuple[float, float]] = {}
        self._negative_logged: set[str] = set()
        self._timer_lock = threading.Lock()
        self._timer_stop: Optional[threading.Event] = None
        self._timer: Optional[threading.Thread] = None
        self._load()
        with self._lock:
            self._prune_unlocked(float(self._clock()))

    def _effective_pause_s(self) -> float:
        return self._pause_s if self._pause_s is not None else AUDITORY_CONVERSATION_PAUSE_S

    def _effective_recall_resets(self) -> bool:
        if self._recall_resets_fade is not None:
            return bool(self._recall_resets_fade)
        return bool(HEARD_CONVERSATIONS_RECALL_RESETS_FADE)

    def _move_corrupt_aside(self, exc: Exception) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        suffix = 0
        while True:
            extra = f".{suffix}" if suffix else ""
            backup = self.path.with_name(f"{self.path.name}.{stamp}{extra}.corrupt")
            try:
                # Reserve a unique name; never replace an earlier backup.
                fd = os.open(str(backup), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                suffix += 1
                continue
            os.close(fd)
            break
        try:
            os.replace(str(self.path), str(backup))
        except Exception:
            try:
                os.unlink(str(backup))
            except OSError:
                pass
            # Do not start an empty store that could overwrite the original.
            raise
        _LOG.error("Corrupt heard-conversation store %s moved to %s: %s", self.path, backup, exc)

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw_bytes = self.path.read_bytes()
        except OSError:
            # A read error is not proof of corruption. Leave the file untouched.
            raise
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("conversations"), list):
                raise ValueError("expected an object with a conversations list")
            conversations = [HeardConversation.from_dict(c) for c in raw["conversations"]]
        except Exception as exc:
            self._move_corrupt_aside(exc)
            self._conversations = []
            return
        self._conversations = conversations
        now = float(self._clock())
        for conv in self._conversations:
            age = now - conv.last_touched_at
            if age < 0 and not conv.significant:
                _LOG.warning(
                    "Heard conversation %s has negative age %.3fs; treating it as 0",
                    conv.id, age,
                )
                self._negative_logged.add(conv.id)
                age = 0.0
            self._age_anchors[conv.id] = (max(0.0, age), float(self._monotonic()))

    def _touch_unlocked(self, conv: HeardConversation, now: float) -> None:
        conv.last_touched_at = now
        self._age_anchors[conv.id] = (0.0, float(self._monotonic()))
        self._negative_logged.discard(conv.id)

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "conversations": [c.to_dict() for c in self._conversations],
        }
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(text)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _prune_unlocked(self, now: float) -> int:
        before = len(self._conversations)
        kept: List[HeardConversation] = []
        mono = float(self._monotonic())
        for conv in self._conversations:
            if conv.significant:
                kept.append(conv)
                continue
            wall_age = now - conv.last_touched_at
            if wall_age < 0:
                if conv.id not in self._negative_logged:
                    _LOG.warning(
                        "Heard conversation %s has negative age %.3fs; using monotonic elapsed time",
                        conv.id, wall_age,
                    )
                    self._negative_logged.add(conv.id)
            else:
                self._negative_logged.discard(conv.id)
            anchor = self._age_anchors.get(conv.id)
            if anchor is None:
                anchor = (max(0.0, wall_age), mono)
                self._age_anchors[conv.id] = anchor
            # A forward wall-clock correction can expire an item on this prune.
            # Keep the greatest age seen so a later backward step cannot undo it.
            age = max(anchor[0] + max(0.0, mono - anchor[1]), wall_age)
            self._age_anchors[conv.id] = (age, mono)
            if age >= self._fade_s:
                # Actually remove: text gone, no shadow copy.
                continue
            kept.append(conv)
        removed = before - len(kept)
        if removed:
            self._conversations = kept
            ids = {c.id for c in kept}
            self._age_anchors = {k: v for k, v in self._age_anchors.items() if k in ids}
            self._negative_logged.intersection_update(ids)
            self._save_unlocked()
        return removed

    def prune_faded(self) -> int:
        """Remove any non-significant conversation whose fade timer has elapsed."""
        with self._lock:
            return self._prune_unlocked(float(self._clock()))

    def start_pruning(
        self,
        *,
        timer_wait: Optional[Callable[[threading.Event, float], bool]] = None,
        keep_until_exit: bool = False,
    ) -> None:
        """Prune now and start one periodic timer, independent of memory reads."""
        if keep_until_exit:
            self._keep_pruning_until_exit = True
        self.prune_faded()
        with self._timer_lock:
            if self._timer is not None and self._timer.is_alive():
                return
            stop = threading.Event()
            self._timer_stop = stop
            wait = timer_wait or (lambda event, interval: event.wait(interval))

            def run() -> None:
                while not wait(stop, HEARD_CONVERSATIONS_PRUNE_INTERVAL_S):
                    if stop.is_set():
                        return
                    try:
                        self.prune_faded()
                    except Exception:
                        _LOG.exception("Periodic heard-conversation pruning failed")

            self._timer = threading.Thread(
                target=run, name="heard-conversations-prune", daemon=True
            )
            self._timer.start()

    def stop_pruning(self) -> None:
        with self._timer_lock:
            stop, timer = self._timer_stop, self._timer
            self._timer_stop = None
            self._timer = None
            if stop is not None:
                stop.set()
        if timer is not None and timer is not threading.current_thread():
            timer.join(timeout=5.0)

    def _open_conversation_unlocked(self) -> Optional[HeardConversation]:
        for conv in reversed(self._conversations):
            if conv.parent_conversation_id is not None:
                continue
            if not conv.closed:
                return conv
            return None
        return None

    def close_on_gap(self) -> bool:
        """End any open conversation on a gap (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, ...)."""
        with self._lock:
            open_conv = self._open_conversation_unlocked()
            if open_conv is None:
                return False
            open_conv.closed = True
            self._save_unlocked()
            return True

    def record_utterance(
        self,
        text: str,
        *,
        hop_start: Optional[int] = None,
        hop_end: Optional[int] = None,
        t_start: Optional[float] = None,
        t_end: Optional[float] = None,
        source_path: str = "hw:ics43434_stereo",
        speaker: Optional[str] = None,
        sound_label: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
        quiet_hops: Optional[int] = None,
    ) -> HeardConversation:
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("utterance text must be non-empty")
        now = float(self._clock())
        pause_limit = self._effective_pause_s()
        with self._lock:
            self._prune_unlocked(now)
            open_conv = self._open_conversation_unlocked()
            append_to_open = False
            if open_conv is not None and open_conv.utterances:
                last = open_conv.utterances[-1]
                quiet_s: float
                if (
                    session_id is not None
                    and last.session_id is not None
                    and session_id != last.session_id
                ):
                    # A different capture session is a hard boundary.
                    quiet_s = float("inf")
                elif quiet_hops is not None and last.quiet_hops is not None:
                    # Only hops the ear reported as quiet count.
                    quiet_s = max(0, int(quiet_hops) - int(last.quiet_hops)) * HOP_SECONDS
                elif quiet_hops is not None or last.quiet_hops is not None:
                    quiet_s = float("inf")
                elif (
                    hop_start is not None
                    and last.hop_end is not None
                    and hop_start > last.hop_end
                ):
                    # Direct callers without Stream A state: hop distance.
                    quiet_s = max(0, hop_start - last.hop_end - 1) * HOP_SECONDS
                else:
                    quiet_s = max(0.0, now - open_conv.ended_at)
                if quiet_s <= pause_limit:
                    append_to_open = True
                else:
                    open_conv.closed = True

            if append_to_open and open_conv is not None:
                utt = HeardUtterance(
                    index=len(open_conv.utterances),
                    text=cleaned,
                    heard_at=now,
                    hop_start=hop_start,
                    hop_end=hop_end,
                    t_start=t_start,
                    t_end=t_end,
                    source_path=source_path,
                    speaker=speaker,
                    sound_label=dict(sound_label) if isinstance(sound_label, dict) else None,
                    session_id=session_id,
                    quiet_hops=quiet_hops,
                )
                open_conv.utterances.append(utt)
                open_conv.ended_at = now
                self._touch_unlocked(open_conv, now)
                self._save_unlocked()
                return HeardConversation.from_dict(open_conv.to_dict())

            conv_id = f"conv_{uuid.uuid4().hex[:12]}"
            utt = HeardUtterance(
                index=0,
                text=cleaned,
                heard_at=now,
                hop_start=hop_start,
                hop_end=hop_end,
                t_start=t_start,
                t_end=t_end,
                source_path=source_path,
                speaker=speaker,
                sound_label=dict(sound_label) if isinstance(sound_label, dict) else None,
                session_id=session_id,
                quiet_hops=quiet_hops,
            )
            conv = HeardConversation(
                id=conv_id,
                utterances=[utt],
                started_at=now,
                ended_at=now,
                last_touched_at=now,
                closed=False,
                significant=False,
            )
            self._conversations.append(conv)
            self._touch_unlocked(conv, now)
            self._save_unlocked()
            return HeardConversation.from_dict(conv.to_dict())

    def recall(
        self, query: Optional[str] = None, *, conversation_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return non-faded conversations and kept spans with timestamps.

        Listing without a query or id does not reset the fade timer. Only an
        explicit query or opening a conversation by id counts as actively
        seeking it. Never drains or consumes live ear items.
        """
        now = float(self._clock())
        q = (query or "").strip().lower()
        cid = (conversation_id or "").strip()
        sought = bool(q or cid)
        resets = self._effective_recall_resets()
        with self._lock:
            self._prune_unlocked(now)
            matched: List[HeardConversation] = []
            for conv in self._conversations:
                if cid:
                    if conv.id == cid:
                        matched.append(conv)
                    continue
                if not q:
                    matched.append(conv)
                    continue
                in_why = bool(conv.significance_why and q in conv.significance_why.lower())
                in_text = any(q in u.text.lower() for u in conv.utterances)
                in_speaker = any(u.speaker and q in u.speaker.lower() for u in conv.utterances)
                if in_why or in_text or in_speaker:
                    matched.append(conv)
            if resets and sought and matched:
                for conv in matched:
                    self._touch_unlocked(conv, now)
                self._save_unlocked()
            return {
                "ok": True,
                "count": len(matched),
                "fade_seconds": self._fade_s,
                "recall_resets_fade": resets,
                "conversations": [c.to_dict() for c in matched],
            }

    def mark_significant(
        self,
        conversation_id: str,
        *,
        utterance_range: Optional[Sequence[int]] = None,
        why: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mark a whole conversation or an utterance span as significant (never fades).

        When utterance_range=(start, end) (inclusive 0-based indices) is given,
        the kept span is stored as its own significant HeardConversation item
        while the original conversation keeps fading on schedule.
        """
        now = float(self._clock())
        cid = (conversation_id or "").strip()
        why_clean = str(why).strip() if why else None
        with self._lock:
            self._prune_unlocked(now)
            target = next((c for c in self._conversations if c.id == cid), None)
            if target is None:
                return {"ok": False, "error": f"conversation {cid!r} not found"}

            if utterance_range is None:
                target.significant = True
                if why_clean is not None:
                    target.significance_why = why_clean
                self._touch_unlocked(target, now)
                self._save_unlocked()
                return {"ok": True, "conversation": target.to_dict()}

            if len(utterance_range) != 2:
                return {
                    "ok": False,
                    "error": "utterance_range must be a 2-element [start, end] inclusive index pair",
                }
            start, end = int(utterance_range[0]), int(utterance_range[1])
            n = len(target.utterances)
            if start < 0 or end < start or end >= n:
                return {
                    "ok": False,
                    "error": f"utterance_range [{start}, {end}] out of bounds for {n} utterance(s)",
                }
            picked = [
                HeardUtterance.from_dict(u.to_dict())
                for u in target.utterances[start : end + 1]
            ]
            span_id = f"span_{uuid.uuid4().hex[:12]}"
            span_conv = HeardConversation(
                id=span_id,
                utterances=picked,
                started_at=picked[0].heard_at,
                ended_at=picked[-1].heard_at,
                last_touched_at=now,
                closed=True,
                significant=True,
                significance_why=why_clean,
                parent_conversation_id=target.id,
                utterance_range=(start, end),
            )
            self._conversations.append(span_conv)
            self._save_unlocked()
            return {"ok": True, "conversation": span_conv.to_dict()}


_DEFAULT_STORE: Optional[HeardConversationStore] = None
_STORE_LOCK = threading.Lock()


def default_heard_conversation_store() -> HeardConversationStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = HeardConversationStore()
        return _DEFAULT_STORE


def set_default_heard_conversation_store(store: Optional[HeardConversationStore]) -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        previous = _DEFAULT_STORE
        _DEFAULT_STORE = store
    if previous is not None and previous is not store:
        previous.stop_pruning()


def reset_default_heard_conversation_store() -> None:
    set_default_heard_conversation_store(None)

class StreamBMemory:
    """Writes ordered Stream B results to memory on the Stream B worker side."""

    def __init__(self) -> None:
        self._stores: List[HeardConversationStore] = []
        self._lock = threading.Lock()

    def _store(self) -> HeardConversationStore:
        store = default_heard_conversation_store()
        with self._lock:
            first = store not in self._stores
            if first:
                self._stores.append(store)
        if first:
            store.start_pruning()
        return store

    def start(self) -> None:
        self._store()

    def stop(self) -> None:
        with self._lock:
            stores = self._stores
            self._stores = []
        for store in stores:
            if not getattr(store, "_keep_pruning_until_exit", False):
                store.stop_pruning()

    def __call__(self, result: Any) -> List[Dict[str, Any]]:
        item = result.to_dict()
        if item.get("provenance") != "hardware":
            return []
        status = item.get("status")
        is_gap = status == "gap_interrupted"
        is_break = bool(item.get("conversation_break")) or is_gap
        text = item.get("text")
        is_words = status == "words" and isinstance(text, str) and bool(text.strip())
        deliver: List[Dict[str, Any]] = []
        memory_written = False

        if is_break or is_words:
            try:
                store = self._store()
                if is_break:
                    store.close_on_gap()
                if is_words:
                    conv = store.record_utterance(
                        text,
                        hop_start=item.get("hop_start"),
                        hop_end=item.get("hop_end"),
                        t_start=item.get("t_start"),
                        t_end=item.get("t_end"),
                        source_path=str(item.get("source_path") or "hw:ics43434_stereo"),
                        speaker=item.get("speaker"),
                        sound_label=item.get("sound_label"),
                        session_id=item.get("session_id"),
                        quiet_hops=item.get("quiet_hops"),
                    )
                    item["conversation_id"] = conv.id
                    memory_written = True
            except Exception as exc:
                memory_written = False
                item.pop("conversation_id", None)
                _LOG.exception("Stream B heard-conversation memory failed")
                deliver.append(
                    {
                        "modality": "auditory",
                        "provenance": "hardware",
                        "status": "decoder_fault",
                        "text": None,
                        "fault_reason": f"heard memory write failed: {exc}",
                        "memory_written": False,
                    }
                )

        if is_words or status == "decoder_fault":
            # The tick and feel paths only hand these to the mind.
            marked = dict(item)
            marked["memory_written"] = memory_written
            deliver.append(marked)
        return deliver
