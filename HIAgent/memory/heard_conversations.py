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
  - Fade counts only awake time, while the body is running (Bob, 2026-12-31
    10:53 PM CT: "I would say they should only count awake time." Time spent
    off is never added. Wall-clock timestamps are display stamps only.
  - Significant conversations (and significant kept spans) never fade.
  - Faded conversations are actually removed from memory and disk (text gone,
    no shadow copy).
  - HEARD_CONVERSATIONS_RECALL_RESETS_FADE = True (confirmed by Bob,
    2026-12-31): recalling a conversation resets its fade timer.
"""
from __future__ import annotations

import atexit
import json
import logging
import math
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

# PLACEHOLDER, for Bob to tune: how often the cumulative awake clock is saved.
AWAKE_CLOCK_CHECKPOINT_S: float = 60.0

_LOG = logging.getLogger(__name__)

ENV_HEARD_CONVERSATIONS_PATH = "EMBODI_HEARD_CONVERSATIONS_PATH"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def default_heard_conversations_path() -> Path:
    env = os.environ.get(ENV_HEARD_CONVERSATIONS_PATH)
    return Path(env) if env else _REPO_ROOT / "data" / "hi_memory" / "heard_conversations.json"


def _awake_value(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("awake clock values must be numbers")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("awake clock values must be finite and non-negative")
    return result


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
    awake_anchor: Optional[float] = None  # awake clock when recorded or last recalled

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
            "awake_anchor": self.awake_anchor,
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
            awake_anchor=(
                _awake_value(data["awake_anchor"])
                if data.get("awake_anchor") is not None
                else None
            ),
        )


class HeardConversationStore:
    """Persistent riding-mind store for HeardConversations with deterministic fade.

    The store keeps one cumulative awake clock in the same file as the
    conversations, saved atomically with them on every write, every
    AWAKE_CLOCK_CHECKPOINT_S, and on clean shutdown. A new process resumes from
    the last saved value and never adds time spent off. A crash loses at most
    the awake time since the last checkpoint (normally one checkpoint
    interval), so a memory fades slightly later, never earlier.

    "Awake" means the running body process that owns the live memory. Only a
    store opened with advance_awake_clock=True, which must hold an exclusive OS
    lock on the sibling lock file, advances the clock and writes. By default
    the store is a reader and reports the last saved awake clock.
    """

    def __init__(
        self,
        path: Optional[str | Path] = None,
        *,
        clock: Callable[[], float] = time.time,
        fade_s: float = HEARD_CONVERSATIONS_FADE_S,
        pause_s: Optional[float] = None,
        recall_resets_fade: Optional[bool] = None,
        monotonic_clock: Optional[Callable[[], float]] = None,
        advance_awake_clock: bool = False,
    ) -> None:
        self.path = Path(path) if path is not None else default_heard_conversations_path()
        self._clock = clock
        self._monotonic = monotonic_clock if monotonic_clock is not None else time.monotonic
        self._fade_s = float(fade_s)
        self._pause_s = float(pause_s) if pause_s is not None else None
        self._recall_resets_fade = recall_resets_fade
        self._lock = threading.Lock()
        self._conversations: List[HeardConversation] = []
        # Cumulative seconds the body has been running, across sessions.
        self._awake = 0.0
        self._mono_last = float(self._monotonic())
        self._closed = False
        self._timer_lock = threading.Lock()
        self._timer_stop: Optional[threading.Event] = None
        self._timer: Optional[threading.Thread] = None
        self._checkpoint_stop: Optional[threading.Event] = None
        self._checkpoint_timer: Optional[threading.Thread] = None
        self._migrated = False
        self._owner_lock: Any = None
        self.advance_awake_clock = False
        self._owner_refused = False
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        if advance_awake_clock:
            self._acquire_owner_lock()
            self._owner_refused = not self.advance_awake_clock
        try:
            self._load()
            with self._lock:
                if self.advance_awake_clock:
                    if self._migrated:
                        self._save_unlocked()
                        self._migrated = False
                    self._prune_unlocked(float(self._clock()))
        except BaseException:
            self._release_owner_lock()
            raise

    def _acquire_owner_lock(self, *, retry: bool = False) -> None:
        """Take the exclusive, non-blocking OS lock, or remain a reader."""
        fh = None
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.lock_path, "a+b")
            try:
                import fcntl
            except ImportError:
                fcntl = None  # type: ignore[assignment]
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif os.name == "nt":
                # Windows CI and hosts: equivalent non-blocking OS lock.
                import msvcrt  # type: ignore[import-not-found]

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                raise OSError("no supported OS file lock")
        except OSError as exc:
            if fh is not None:
                fh.close()
            _LOG.log(
                logging.DEBUG if retry else logging.WARNING,
                "Refused awake-clock ownership of %s (%s); opening read-only, "
                "this store will not advance or write the clock",
                self.path, exc,
            )
            return
        self._owner_lock = fh
        self.advance_awake_clock = True

    def _release_owner_lock(self) -> None:
        fh = self._owner_lock
        self._owner_lock = None
        self.advance_awake_clock = False
        if fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt  # type: ignore[import-not-found]

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                _LOG.exception("Could not unlock heard-conversation store %s", self.path)
            finally:
                # Keep the lock file itself so all processes lock the same inode.
                fh.close()

    def _retry_owner_unlocked(self) -> None:
        """Non-blocking retry for a store that requested ownership and was refused."""
        if not self._owner_refused or self._closed or self.advance_awake_clock:
            return
        self._acquire_owner_lock(retry=True)
        if not self.advance_awake_clock:
            return
        try:
            # Start from the persisted clock. Time spent refused is not awake time.
            self._conversations = []
            self._awake = 0.0
            self._migrated = False
            self._load()
            self._mono_last = float(self._monotonic())
            if self._migrated:
                self._save_unlocked()
                self._migrated = False
            self._prune_unlocked(float(self._clock()))
        except BaseException:
            self._release_owner_lock()
            raise
        self._owner_refused = False
        _LOG.info("Acquired awake-clock ownership of %s", self.path)

    def _can_run_timers(self) -> bool:
        return not self._closed and (self.advance_awake_clock or self._owner_refused)

    def _write_owner_unlocked(self) -> None:
        self._retry_owner_unlocked()
        self._require_owner_unlocked()

    def _require_owner_unlocked(self) -> None:
        if not self.advance_awake_clock or self._closed:
            raise RuntimeError(
                f"this store does not own heard-conversation memory {self.path}; "
                "it is read-only"
            )

    def _refresh_reader_unlocked(self) -> None:
        if not self.advance_awake_clock:
            self._conversations = []
            self._awake = 0.0
            self._load()

    def _awake_now_unlocked(self) -> float:
        if self.advance_awake_clock and not self._closed:
            mono = float(self._monotonic())
            delta = mono - self._mono_last
            self._mono_last = mono
            if delta > 0:
                self._awake += delta
        return self._awake

    def awake_seconds(self) -> float:
        with self._lock:
            self._refresh_reader_unlocked()
            return self._awake_now_unlocked()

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
            awake = _awake_value(raw.get("awake_seconds", 0.0))
        except Exception as exc:
            if not self.advance_awake_clock:
                raise RuntimeError(
                    f"corrupt heard-conversation store {self.path}; read-only store left it unchanged"
                ) from exc
            self._move_corrupt_aside(exc)
            self._conversations = []
            return
        self._conversations = conversations
        self._awake = awake
        self._mono_last = float(self._monotonic())
        for conv in self._conversations:
            if conv.awake_anchor is None:
                # Migration: start a full awake week now. Never fade on migration.
                conv.awake_anchor = awake
                self._migrated = True
        if "awake_seconds" not in raw:
            self._migrated = True

    def _touch_unlocked(self, conv: HeardConversation, now: float) -> None:
        conv.last_touched_at = now
        conv.awake_anchor = self._awake_now_unlocked()

    def _save_unlocked(self) -> None:
        if not self.advance_awake_clock:
            raise RuntimeError(
                f"this store does not own heard-conversation memory {self.path}; "
                "it is read-only"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "awake_seconds": self._awake_now_unlocked(),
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
        awake = self._awake_now_unlocked()
        for conv in self._conversations:
            if conv.significant:
                kept.append(conv)
                continue
            if conv.awake_anchor is None:
                conv.awake_anchor = awake
                kept.append(conv)
                continue
            if (awake - conv.awake_anchor) >= self._fade_s:
                # Actually remove: text gone, no shadow copy.
                continue
            kept.append(conv)
        removed = before - len(kept)
        if removed:
            self._conversations = kept
            self._save_unlocked()
        return removed

    def checkpoint(self) -> None:
        """Atomically save the awake clock together with the conversations."""
        with self._lock:
            self._retry_owner_unlocked()
            if self.advance_awake_clock and not self._closed and (
                self.path.exists() or self._conversations
            ):
                self._save_unlocked()

    def prune_faded(self) -> int:
        """Remove any non-significant conversation whose fade timer has elapsed."""
        with self._lock:
            if not self.advance_awake_clock or self._closed:
                return 0
            return self._prune_unlocked(float(self._clock()))

    def start_pruning(
        self,
        *,
        timer_wait: Optional[Callable[[threading.Event, float], bool]] = None,
        keep_until_exit: bool = False,
    ) -> None:
        """Prune now and start one periodic timer, independent of memory reads."""
        if not self._can_run_timers():
            return
        if keep_until_exit:
            self._keep_pruning_until_exit = True
        self.prune_faded()
        self.start_checkpointing()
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

    def start_checkpointing(
        self,
        *,
        timer_wait: Optional[Callable[[threading.Event, float], bool]] = None,
    ) -> None:
        """Periodically save the awake clock while the body is running."""
        with self._timer_lock:
            if not self._can_run_timers():
                return
            if self._checkpoint_timer is not None and self._checkpoint_timer.is_alive():
                return
            stop = threading.Event()
            self._checkpoint_stop = stop
            wait = timer_wait or (lambda event, interval: event.wait(interval))

            def run() -> None:
                while not wait(stop, AWAKE_CLOCK_CHECKPOINT_S):
                    if stop.is_set():
                        return
                    try:
                        self.checkpoint()
                    except Exception:
                        _LOG.exception("Periodic awake-clock checkpoint failed")

            self._checkpoint_timer = threading.Thread(
                target=run, name="heard-conversations-checkpoint", daemon=True
            )
            self._checkpoint_timer.start()

    def stop_pruning(self) -> None:
        with self._timer_lock:
            timers = [
                (self._timer_stop, self._timer),
                (self._checkpoint_stop, self._checkpoint_timer),
            ]
            self._timer_stop = None
            self._timer = None
            self._checkpoint_stop = None
            self._checkpoint_timer = None
            for stop, _timer in timers:
                if stop is not None:
                    stop.set()
        for _stop, timer in timers:
            if timer is not None and timer is not threading.current_thread():
                timer.join(timeout=5.0)

    def close(self) -> None:
        """Clean shutdown: save the awake clock, stop counting, release ownership."""
        with self._lock:
            reader = not self.advance_awake_clock
            if reader:
                # A refused reader must not take ownership just to shut down.
                self._closed = True
                self._owner_refused = False
        if reader:
            self.stop_pruning()
            return
        self.stop_pruning()
        with self._lock:
            if self._closed:
                return
            try:
                self._awake_now_unlocked()
                self._closed = True
                if self.path.exists() or self._conversations:
                    self._save_unlocked()
            finally:
                self._release_owner_lock()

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
            self._write_owner_unlocked()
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
            self._write_owner_unlocked()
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
            if resets and sought:
                self._retry_owner_unlocked()
            if not self.advance_awake_clock or self._closed:
                self._refresh_reader_unlocked()
            else:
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
                if not self.advance_awake_clock or self._closed:
                    return {
                        "ok": True,
                        "count": len(matched),
                        "fade_seconds": self._fade_s,
                        "recall_resets_fade": False,
                        "warning": (
                            "this store does not own heard-conversation memory; "
                            "this read-only recall did not reset the fade timer. "
                            "Recall through the running body to reset it."
                        ),
                        "conversations": [c.to_dict() for c in matched],
                    }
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
            self._retry_owner_unlocked()
            if not self.advance_awake_clock or self._closed:
                return {
                    "ok": False,
                    "error": "this store does not own heard-conversation memory; it is read-only",
                }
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
                awake_anchor=self._awake_now_unlocked(),
            )
            self._conversations.append(span_conv)
            self._save_unlocked()
            return {"ok": True, "conversation": span_conv.to_dict()}


_DEFAULT_STORE: Optional[HeardConversationStore] = None
_STORE_LOCK = threading.Lock()
_EXIT_REGISTERED = False


def close_default_heard_conversation_store() -> None:
    """Clean-shutdown checkpoint for the default store, if one exists."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        store = _DEFAULT_STORE
        _DEFAULT_STORE = None
    if store is not None:
        store.close()


def _close_default_at_exit() -> None:
    try:
        close_default_heard_conversation_store()
    except Exception:
        _LOG.exception("Could not save the awake clock at exit")


def default_heard_conversation_store() -> HeardConversationStore:
    """Return the shared store. If none exists, open a reader that adds no awake time."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = HeardConversationStore()
        return _DEFAULT_STORE


def open_owned_heard_conversation_store() -> HeardConversationStore:
    """Called by the running live body to own, advance, and checkpoint the clock."""
    global _DEFAULT_STORE, _EXIT_REGISTERED
    with _STORE_LOCK:
        current = _DEFAULT_STORE
        if current is not None and (
            current.advance_awake_clock
            or getattr(current, "_injected", False)
            or getattr(current, "_owner_refused", False)
        ):
            return current
        path = current.path if current is not None else None
        owner = HeardConversationStore(path, advance_awake_clock=True)
        _DEFAULT_STORE = owner
        owner._checkpoint_until_exit = True  # type: ignore[attr-defined]
        owner.start_checkpointing()
        if not _EXIT_REGISTERED:
            atexit.register(_close_default_at_exit)
            _EXIT_REGISTERED = True
        return owner


def set_default_heard_conversation_store(store: Optional[HeardConversationStore]) -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        previous = _DEFAULT_STORE
        _DEFAULT_STORE = store
        if store is not None:
            store._injected = True  # type: ignore[attr-defined]
    if previous is not None and previous is not store:
        # The replaced store ends its session and releases the single-writer lock.
        previous.close()



def reset_default_heard_conversation_store() -> None:
    set_default_heard_conversation_store(None)

class StreamBMemory:
    """Writes ordered Stream B results to memory on the Stream B worker side."""

    def __init__(self) -> None:
        self._stores: List[HeardConversationStore] = []
        self._lock = threading.Lock()

    def _store(self) -> HeardConversationStore:
        store = open_owned_heard_conversation_store()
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
            # Save progress. The body may still be running after the ears stop,
            # so only the body's shutdown freezes the awake clock.
            if not getattr(store, "_keep_pruning_until_exit", False):
                store.stop_pruning()
            if getattr(store, "_checkpoint_until_exit", False):
                store.start_checkpointing()
            try:
                store.checkpoint()
            except Exception:
                _LOG.exception("Could not save the awake clock when Stream B stopped")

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
                if is_words:
                    # The words were decoded. Deliver them once below, marked as
                    # not stored, rather than reporting a decoder failure.
                    item["fault_reason"] = f"heard memory write failed: {exc}"
                else:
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
