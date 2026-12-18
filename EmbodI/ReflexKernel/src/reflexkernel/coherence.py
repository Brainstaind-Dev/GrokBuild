"""
Coherence boundary (Q1, Bob 2026-12-12): its own module, downstream of ReflexKernel.

Same process, same tick: `Coherence.attach(kernel)` registers a plain callback that the kernel
calls at the end of `step()` on the calling thread. No thread, queue, socket, or IPC hop.

The kernel carries honest `Residual` records and never interprets them. This layer reads them
and fuses upward. Absence is noticed here, above the cord: a channel is absent once it has
reported NOT_CONNECTED for ABSENCE_POLL_THRESHOLD consecutive polls (Bob's pen: 5).
A READ_ERROR, INVALID_READING or STAGE_ERROR (state FAULT) is not missing and never counts.

Rest tiers (Bob 2026-12-13): the rest band and tiers live here, not on the record. Each answered
record's `rest_departure` (signed raw count minus the seat's witnessed centre) is placed in a tier:
  REST             inside the seat's witnessed band
  FAINT_DEPARTURE  above the resting wobble, below touch. Ambiguous by nature, so it carries no name
                   and no guess: only the signed departure, its direction, site, tick, seq, t_read.
                   Fusion across pads and other senses reads it later, from that order.
  TOUCH            above the faint tier, a continuous gradient (`touch_excess`), not a switch
  UNKNOWN          anything we cannot honestly place (see `place()`). Never REST by default.
Every edge is unset until Bob sets it; there are no numeric defaults. Edges are magnitudes of the
departure and are inclusive on their lower side: |d| <= rest_max is REST, |d| <= faint_max is FAINT.

Not the theater module `abstraction/coherence.py` (prose sensations). Nothing here writes to the
feel-cache or any felt output; how rest or absence reaches the HI is not decided here (R151).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable, Optional, Tuple

from .types import Residual, ResidualReason, ResidualState, RestStatus

ABSENCE_POLL_THRESHOLD = 5  # Bob's pen, 2026-12-12


class RestTier(str, Enum):
    UNKNOWN = "UNKNOWN"
    REST = "REST"
    FAINT_DEPARTURE = "FAINT_DEPARTURE"
    TOUCH = "TOUCH"


@dataclass(frozen=True)
class RestTierEdges:
    """Magnitude edges on |rest_departure|, in raw counts. All unset until Bob's pen; no defaults."""

    rest_max: Optional[float] = None   # |d| <= rest_max: inside the witnessed band
    faint_max: Optional[float] = None  # rest_max < |d| <= faint_max: faint departure; above: touch

    def __post_init__(self) -> None:
        for name in ("rest_max", "faint_max"):
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0):
                raise ValueError(f"{name} must be a finite, non-negative number or None")
        if self.rest_max is not None and self.faint_max is not None and self.faint_max < self.rest_max:
            raise ValueError("faint_max cannot sit below rest_max")

    @property
    def set(self) -> bool:
        return self.rest_max is not None and self.faint_max is not None


@dataclass(frozen=True)
class ChannelCoherence:
    stage_id: str
    channel: int
    site: Optional[str]
    state: ResidualState
    reason: Optional[ResidualReason]
    polls_missed: int
    absence_noticed: bool
    # Ordering, so travel across sites and ticks can be rebuilt later.
    tick: int = 0
    seq: int = 0
    t_read: float = 0.0
    # Rest tiers. departure is carried whenever the record has one; the tier says whether it can be placed.
    tier: RestTier = RestTier.UNKNOWN
    departure: Optional[float] = None    # signed raw counts from the seat's witnessed centre
    direction: Optional[int] = None      # sign of departure: -1 or +1 (None when departure is None or 0)
    touch_excess: Optional[float] = None  # TOUCH only: |departure| - faint_max, grows with the departure
    # H-b / H-d: carried from the record. True = at or above the seat's witnessed ceiling, more unknown.
    # A touch-pad fact: the gradient tops out here. Never harm, and no magnitude is read as harm.
    clipped: bool = False


@dataclass(frozen=True)
class CoherenceFrame:
    tick: int
    channels: Tuple[ChannelCoherence, ...]
    seq: int = 0  # strictly increasing per Coherence instance, one per tick

    @property
    def absent(self) -> Tuple[ChannelCoherence, ...]:
        return tuple(c for c in self.channels if c.absence_noticed)


def place(r: Residual, edges: RestTierEdges) -> Tuple[RestTier, Optional[float]]:
    """(tier, touch_excess). UNKNOWN unless the seat has a witnessed rest, edges are set, and the read answered."""
    if r.state not in (ResidualState.PRESENT, ResidualState.QUIET):
        return RestTier.UNKNOWN, None
    if r.rest_status is not RestStatus.WITNESSED or r.rest_departure is None:
        return RestTier.UNKNOWN, None
    if not edges.set:
        return RestTier.UNKNOWN, None
    mag = abs(r.rest_departure)
    if mag <= edges.rest_max:  # type: ignore[operator]
        return RestTier.REST, None
    if mag <= edges.faint_max:  # type: ignore[operator]
        return RestTier.FAINT_DEPARTURE, None
    return RestTier.TOUCH, mag - edges.faint_max  # type: ignore[operator]


def _direction(d: Optional[float]) -> Optional[int]:
    if d is None or d == 0:
        return None
    return 1 if d > 0 else -1


def fuse(
    tick: int,
    residuals: Iterable[Residual],
    edges: Optional[RestTierEdges] = None,
    seq: int = 0,
) -> CoherenceFrame:
    """One frame from one tick's records. Pure: same records, edges and seq give the same frame."""
    e = edges if edges is not None else RestTierEdges()
    out = []
    for r in residuals:
        tier, excess = place(r, e)
        out.append(
            ChannelCoherence(
                stage_id=r.stage_id,
                channel=r.channel,
                site=r.site,
                state=r.state,
                reason=r.reason,
                polls_missed=r.polls_missed,
                absence_noticed=(
                    r.state is ResidualState.NOT_REACHED
                    and r.polls_missed >= ABSENCE_POLL_THRESHOLD
                ),
                tick=tick,
                seq=seq,
                t_read=r.t_read,
                tier=tier,
                departure=r.rest_departure,
                direction=_direction(r.rest_departure),
                touch_excess=excess,
                clipped=r.clipped,
            )
        )
    return CoherenceFrame(tick=tick, channels=tuple(out), seq=seq)


class Coherence:
    """Holds the latest frame. Attach once per kernel. Edges are injected; unset by default."""

    def __init__(self, edges: Optional[RestTierEdges] = None) -> None:
        self.edges = edges if edges is not None else RestTierEdges()
        self.last_frame: Optional[CoherenceFrame] = None
        self._seq = 0

    def on_tick(self, tick: int, residuals: Tuple[Any, ...]) -> None:
        self._seq += 1
        self.last_frame = fuse(tick, residuals, self.edges, self._seq)

    @classmethod
    def attach(cls, kernel: Any, edges: Optional[RestTierEdges] = None) -> "Coherence":
        c = cls(edges)
        kernel.add_tick_listener(c.on_tick)
        return c
