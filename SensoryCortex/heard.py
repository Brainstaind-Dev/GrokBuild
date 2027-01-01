"""Heard line and onset wake for live hearing (H-ao a, H-ap b), revised 12-30.

Hearing is worded as HEARD, never as felt or on the skin, and never through
the ear_L / ear_R touch zones. The heard line uses hold states and gaps only,
in plain words, with no dB or envelope numbers. The ear alone cannot tell a
person from a dishwasher, so the default wording never claims "someone".

Re-attention: an onset edge (quiet -> present) wakes the mind only when the
continuous quiet before it lasted longer than AUDITORY_CONVERSATION_PAUSE_S.
The first onset after the ear opens always wakes. Evaluated once per onset
edge, never per hop.

Presence: after any sound, quiet keeps a held presence on the heard line. It
lapses only after AUDITORY_PRESENCE_HOLD_S of continuous quiet. A lapse never
wakes the mind. No presence exists before the first sound.

Gaps (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, ...) are "not reached". They never
count as quiet and never end presence. While a gap is open the heard line says
"ears not reached". Only actual quiet hops add to the quiet count.

Gap-resume choice (conservative, flagged): after a gap closes, the quiet count
RESTARTS from zero instead of resuming where it paused. Restarting keeps
presence longer and makes a re-attention wake less likely, because the quiet
before the gap is not counted.

Timeline: both timers count hops on the audio path's own hop timeline
(hop_index, one 50 ms hop), never wall-clock time.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Iterable, List, Optional, Protocol

HEARD_EAR_OPENED = "ear opened"
HEARD_QUIET = "quiet"
HEARD_PRESENT = "a sound present"
HEARD_PRESENCE_HELD = "quiet, presence held"
HEARD_PRESENCE_CONFIRMED = "quiet, someone still here"
HEARD_NOT_REACHED = "ears not reached"

PRESENT_HOLDS = frozenset({"present", "present-and-quiet"})
QUIET_HOLDS = frozenset({"empty", "linger"})

WAKE_CUE_ONSET = "auditory onset"
WAKE_CUE_OMISSION = "auditory sound stopped"

# One hop on the audio path timeline: 800 samples at 16 kHz = 50 ms
# (auditory_bank_core.HOP / SAMPLE_RATE). Not a threshold.
HOP_SECONDS: float = 0.05

# PLACEHOLDER, for Bob to set: a conversational pause. An onset wakes the mind
# again only if the continuous quiet before it lasted longer than this.
AUDITORY_CONVERSATION_PAUSE_S: float = 20.0

# PLACEHOLDER, for Bob to set: how long held presence survives continuous quiet
# after a sound before it lapses. A lapse does not wake the mind.
AUDITORY_PRESENCE_HOLD_S: float = 1800.0

# PLACEHOLDER, for Bob to decide: whether a real quiet after presence
# (omission) wakes the HI. Conservative default False: it never wakes.
# A gap is never an omission, and a presence lapse never wakes.
AUDITORY_OMISSION_WAKES: bool = False


class PresenceSource(Protocol):
    """Seam for a future sense (voice label, camera, touch) to confirm presence.

    confirm_presence() returns True only when that sense confirms someone is
    still here. It may later replace the presence clock. Nothing here builds
    such a sense.
    """

    def confirm_presence(self) -> bool:
        ...


class NoPresenceConfirmation:
    """Default: confirms nothing."""

    def confirm_presence(self) -> bool:
        return False


_PRESENCE_SOURCE: PresenceSource = NoPresenceConfirmation()


def set_presence_source(source: Optional[PresenceSource]) -> None:
    global _PRESENCE_SOURCE
    _PRESENCE_SOURCE = source if source is not None else NoPresenceConfirmation()


def _confirmed() -> bool:
    try:
        return bool(_PRESENCE_SOURCE.confirm_presence())
    except Exception:
        return False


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
    """Tracks heard state across mind reads, on the hop timeline."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.last: Optional[str] = None  # "present" | "quiet" | "opened" | "gap"
        self.heard_sound = False
        self.presence_held = False
        self.first_onset_done = False
        self.quiet_hops = 0  # continuous actual quiet hops since sound or gap close
        self.pending_cues: List[str] = []

    def _quiet_seconds(self) -> float:
        return self.quiet_hops * HOP_SECONDS

    def observe(self, items: Iterable[Dict[str, Any]]) -> None:
        for item in items:
            if item.get("kind") == "gap":
                reason = str(item.get("reason") or "")
                if reason == "EAR_OPENED":
                    self.last = "opened"
                else:
                    self.last = "gap"
                    # Gap-resume choice: restart the quiet count after the gap.
                    self.quiet_hops = 0
                continue
            cls = _hold_class(item)
            if cls is None:
                continue
            prev = self.last
            if prev == "gap":
                self.quiet_hops = 0  # gap closed: quiet counting restarts
            if cls == "present":
                if prev in ("quiet", "opened"):
                    if not self.first_onset_done:
                        self.pending_cues.append(WAKE_CUE_ONSET)
                        self.first_onset_done = True
                    elif self._quiet_seconds() > AUDITORY_CONVERSATION_PAUSE_S:
                        self.pending_cues.append(WAKE_CUE_ONSET)
                self.heard_sound = True
                self.presence_held = True
                self.quiet_hops = 0
            else:
                if prev == "present" and AUDITORY_OMISSION_WAKES:
                    self.pending_cues.append(WAKE_CUE_OMISSION)
                self.quiet_hops += 1
                if self.presence_held and self._quiet_seconds() >= AUDITORY_PRESENCE_HOLD_S:
                    self.presence_held = False  # lapse; never a wake
            self.last = cls

    def take_cues(self) -> List[str]:
        cues, self.pending_cues = self.pending_cues, []
        return cues

    def heard_line(self) -> Optional[str]:
        if self.last is None:
            return None
        if self.last == "gap":
            word = HEARD_NOT_REACHED
        elif self.last == "opened":
            word = HEARD_EAR_OPENED
        elif self.last == "present":
            word = HEARD_PRESENT
        elif self.presence_held:
            word = HEARD_PRESENCE_CONFIRMED if _confirmed() else HEARD_PRESENCE_HELD
        elif self.heard_sound and _confirmed():
            word = HEARD_PRESENCE_CONFIRMED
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


# Delivery slot for onset cues (F1). Whoever drains and observes the ear (the
# Saddle background tick, a feel read, anything) leaves new cues here. Only an
# HI-facing feel read takes them, and it takes each cue exactly once.
_PENDING_DELIVERY: List[str] = []


def hold_cues_for_delivery(cues: Iterable[str]) -> None:
    with _LOCK:
        _PENDING_DELIVERY.extend(cues)


def deliver_pending_cues() -> List[str]:
    """Take the cues waiting for the HI, once."""
    with _LOCK:
        cues = list(_PENDING_DELIVERY)
        _PENDING_DELIVERY.clear()
        return cues


_PENDING_SPEECH: List[Dict[str, Any]] = []


def hold_speech_for_delivery(items: Iterable[Dict[str, Any]]) -> None:
    """Queue Stream B heard-speech items for the next HI-facing feel read."""
    with _LOCK:
        for item in items:
            if isinstance(item, dict):
                from reflexkernel.perception.stream_b_speech import STREAM_B_RESULTS_MAX

                if len(_PENDING_SPEECH) >= STREAM_B_RESULTS_MAX:
                    del _PENDING_SPEECH[0]
                    logging.getLogger(__name__).warning(
                        "Heard-speech delivery buffer full; dropped the oldest undelivered item"
                    )
                _PENDING_SPEECH.append(dict(item))


def deliver_pending_speech() -> List[Dict[str, Any]]:
    """Take the heard-speech items waiting for the HI, once."""
    with _LOCK:
        out = list(_PENDING_SPEECH)
        _PENDING_SPEECH.clear()
        return out


def clear_pending_speech() -> None:
    with _LOCK:
        _PENDING_SPEECH.clear()


def clear_pending_delivery() -> None:
    with _LOCK:
        _PENDING_DELIVERY.clear()
        _PENDING_SPEECH.clear()
