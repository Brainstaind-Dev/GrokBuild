"""Riding mind memory for heard conversations (Stream B).

Stored unit: HeardConversation, made of ordered HeardUtterance phrases (or
occasionally a single word). Individual words are never stored as separate units.

Grouping (first choice, flagged for Bob):
  - A conversation ends after more than AUDITORY_CONVERSATION_PAUSE_S of quiet
    (reuses the PR #27 constant from SensoryCortex.heard; no new number).
  - Any gap (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, EAR_OPENED, gap_interrupted)
    also ends the open conversation so nothing is stitched across a gap (H-r).

Depreciation / fade (Bob's ruling, 2026-12-31):
  - HEARD_CONVERSATIONS_FADE_S = 7 days (Bob's number).
  - Significant conversations (and significant kept spans) never fade.
  - Faded conversations are actually removed from memory and disk (text gone,
    no shadow copy).
  - HEARD_CONVERSATIONS_RECALL_RESETS_FADE = True (Eve's reading, pending
    Bob's confirmation): recalling a conversation resets its fade timer.
"""
from __future__ import annotations

import json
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

# PENDING BOB'S CONFIRMATION (Eve's reading, not yet confirmed by Bob):
# actively recalling a conversation resets its fade timer.
HEARD_CONVERSATIONS_RECALL_RESETS_FADE: bool = True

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
    ) -> None:
        self.path = Path(path) if path is not None else default_heard_conversations_path()
        self._clock = clock
        self._fade_s = float(fade_s)
        self._pause_s = float(pause_s) if pause_s is not None else None
        self._recall_resets_fade = recall_resets_fade
        self._lock = threading.Lock()
        self._conversations: List[HeardConversation] = []
        self._load()

    def _effective_pause_s(self) -> float:
        return self._pause_s if self._pause_s is not None else AUDITORY_CONVERSATION_PAUSE_S

    def _effective_recall_resets(self) -> bool:
        if self._recall_resets_fade is not None:
            return bool(self._recall_resets_fade)
        return bool(HEARD_CONVERSATIONS_RECALL_RESETS_FADE)

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        items = raw.get("conversations") if isinstance(raw, dict) else None
        if isinstance(items, list):
            self._conversations = [HeardConversation.from_dict(c) for c in items]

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
        for conv in self._conversations:
            if conv.significant:
                kept.append(conv)
                continue
            if (now - conv.last_touched_at) >= self._fade_s:
                # Actually remove: text gone, no shadow copy.
                continue
            kept.append(conv)
        removed = before - len(kept)
        if removed:
            self._conversations = kept
            self._save_unlocked()
        return removed

    def prune_faded(self) -> int:
        """Remove any non-significant conversation whose fade timer has elapsed."""
        with self._lock:
            return self._prune_unlocked(float(self._clock()))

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
                quiet_s: Optional[float] = None
                if (
                    hop_start is not None
                    and last.hop_end is not None
                    and hop_start > last.hop_end
                ):
                    # Quiet hops strictly between last.hop_end and hop_start
                    quiet_hops = max(0, hop_start - last.hop_end - 1)
                    quiet_s = quiet_hops * HOP_SECONDS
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
                )
                open_conv.utterances.append(utt)
                open_conv.ended_at = now
                open_conv.last_touched_at = now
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
            self._save_unlocked()
            return HeardConversation.from_dict(conv.to_dict())

    def recall(self, query: Optional[str] = None) -> Dict[str, Any]:
        """Return non-faded conversations and kept spans with timestamps.

        Never drains or consumes live ear items.
        """
        now = float(self._clock())
        q = (query or "").strip().lower()
        resets = self._effective_recall_resets()
        with self._lock:
            self._prune_unlocked(now)
            matched: List[HeardConversation] = []
            for conv in self._conversations:
                if not q:
                    matched.append(conv)
                    continue
                in_why = bool(conv.significance_why and q in conv.significance_why.lower())
                in_text = any(q in u.text.lower() for u in conv.utterances)
                in_speaker = any(u.speaker and q in u.speaker.lower() for u in conv.utterances)
                if in_why or in_text or in_speaker:
                    matched.append(conv)
            if resets and matched:
                for conv in matched:
                    conv.last_touched_at = now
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
                target.last_touched_at = now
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
        _DEFAULT_STORE = store


def reset_default_heard_conversation_store() -> None:
    set_default_heard_conversation_store(None)
