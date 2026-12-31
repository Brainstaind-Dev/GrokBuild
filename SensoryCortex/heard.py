"""Heard line and onset wake for live hearing (H-ao a, H-ap b).

Hearing is worded as HEARD, never as felt or on the skin, and never through
the ear_L / ear_R touch zones. The heard line uses hold states and gaps only,
in plain words, with no dB or envelope numbers.

The onset wake watches hold-state edges across the auditory items the mind is
handed and, once per edge, writes an auditory cue into delta_from_last so the
existing "auditory" wake word in HIAgent should_wake has a writer.

Guards:
- EAR_OPENED (the waking hush) is not a sound and does not wake.
- A gap (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, ...) is "not reached". It never
  counts as quiet, and leaving or entering a gap is never an edge.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Iterable, List, Optional

HEARD_EAR_OPENED = "ear opened"
HEARD_QUIET = "quiet"
HEARD_PRESENT = "a sound present"
HEARD_STOPPED = "sound stopped"
HEARD_NOT_REACHED = "ears not reached"

PRESENT_HOLDS = frozenset({"present", "present-and-quiet"})
QUIET_HOLDS = frozenset({"empty", "linger"})

WAKE_CUE_ONSET = "auditory onset"
WAKE_CUE_OMISSION = "auditory sound stopped"

# PLACEHOLDER, for Bob to set: how many onset edges (not present -> present)
# may wake the HI before further onsets stop waking (habituation).
# Conservative default 1: only the first onset of a sitting wakes; later
# onsets are heard but do not wake. None would mean no habituation limit.
AUDITORY_HABITUATION_COUNT: Optional[int] = 1

# PLACEHOLDER, for Bob to decide: whether a real quiet after presence
# (omission) wakes the HI. Conservative default False: it never wakes.
# A gap is never an omission.
AUDITORY_OMISSION_WAKES: bool = False


def _hold_class(item: Dict[str, Any]) -> Optional[str]:
    if item.get("kind") != "hop":
        return None
    hold = item.get("hold")
    if hold in PRESENT_HOLDS:
        return "present"
    if hold in QUIET_HOLDS:
        return "quiet"
    return None


class HeardState:
    """Tracks the last heard state across mind reads."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.last: Optional[str] = None  # "present" | "quiet" | "opened" | "gap"
        self.last_quiet_hold: Optional[str] = None
        self.stopped = False  # last edge into quiet came from present
        self.onset_count = 0
        self.pending_cues: List[str] = []

    def observe(self, items: Iterable[Dict[str, Any]]) -> None:
        for item in items:
            if item.get("kind") == "gap":
                reason = str(item.get("reason") or "")
                self.last = "opened" if reason == "EAR_OPENED" else "gap"
                self.stopped = False
                continue
            cls = _hold_class(item)
            if cls is None:
                continue
            prev = self.last
            if cls == "present":
                if prev in ("quiet", "opened"):
                    self.onset_count += 1
                    limit = AUDITORY_HABITUATION_COUNT
                    if limit is None or self.onset_count <= int(limit):
                        self.pending_cues.append(WAKE_CUE_ONSET)
                self.stopped = False
            else:
                if prev == "present":
                    self.stopped = True
                    if AUDITORY_OMISSION_WAKES:
                        self.pending_cues.append(WAKE_CUE_OMISSION)
                elif prev not in ("quiet",):
                    self.stopped = False
                self.last_quiet_hold = item.get("hold")
            self.last = cls

    def take_cues(self) -> List[str]:
        cues, self.pending_cues = self.pending_cues, []
        return cues

    def heard_line(self) -> Optional[str]:
        if self.last is None:
            return None
        if self.last == "opened":
            word = HEARD_EAR_OPENED
        elif self.last == "gap":
            word = HEARD_NOT_REACHED
        elif self.last == "present":
            word = HEARD_PRESENT
        elif self.stopped or self.last_quiet_hold == "linger":
            word = HEARD_STOPPED
        else:
            word = HEARD_QUIET
        return "heard: " + word


_STATE = HeardState()
_LOCK = threading.Lock()


def observe_auditory(items: Iterable[Dict[str, Any]]) -> List[str]:
    with _LOCK:
        _STATE.observe(items)
        return _STATE.take_cues()


def current_heard_line() -> Optional[str]:
    with _LOCK:
        return _STATE.heard_line()


def reset_heard_state() -> None:
    with _LOCK:
        _STATE.reset()


def add_cues_to_delta(delta: Any, cues: List[str]) -> Any:
    if not cues:
        return delta
    base = str(delta or "").strip()
    extra = "; ".join(dict.fromkeys(cues))
    return f"{base}; {extra}" if base else extra
