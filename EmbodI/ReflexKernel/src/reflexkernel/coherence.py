"""
Coherence boundary (Q1, Bob 2026-12-12): its own module, downstream of ReflexKernel.

Same process, same tick: `Coherence.attach(kernel)` registers a plain callback that the kernel
calls at the end of `step()` on the calling thread. No thread, queue, socket, or IPC hop.

The kernel carries honest `Residual` records and never interprets them. This layer reads them
and fuses upward. Absence is noticed here, above the cord: a channel is absent once it has
reported NOT_CONNECTED for ABSENCE_POLL_THRESHOLD consecutive polls (Bob's pen: 5).
A READ_ERROR, INVALID_READING or STAGE_ERROR (state FAULT) is not missing and never counts.

Not the theater module `abstraction/coherence.py` (prose sensations). Nothing here writes to the
feel-cache or any felt output; how absence reaches the HI is not decided here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Tuple

from .types import Residual, ResidualReason, ResidualState

ABSENCE_POLL_THRESHOLD = 5  # Bob's pen, 2026-12-12


@dataclass(frozen=True)
class ChannelCoherence:
    stage_id: str
    channel: int
    site: Optional[str]
    state: ResidualState
    reason: Optional[ResidualReason]
    polls_missed: int
    absence_noticed: bool


@dataclass(frozen=True)
class CoherenceFrame:
    tick: int
    channels: Tuple[ChannelCoherence, ...]

    @property
    def absent(self) -> Tuple[ChannelCoherence, ...]:
        return tuple(c for c in self.channels if c.absence_noticed)


def fuse(tick: int, residuals: Iterable[Residual]) -> CoherenceFrame:
    """One frame from one tick's records. Pure: same records, same frame."""
    return CoherenceFrame(
        tick=tick,
        channels=tuple(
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
            )
            for r in residuals
        ),
    )


class Coherence:
    """Holds the latest frame. Attach once per kernel."""

    def __init__(self) -> None:
        self.last_frame: Optional[CoherenceFrame] = None

    def on_tick(self, tick: int, residuals: Tuple[Any, ...]) -> None:
        self.last_frame = fuse(tick, residuals)

    @classmethod
    def attach(cls, kernel: Any) -> "Coherence":
        c = cls()
        kernel.add_tick_listener(c.on_tick)
        return c
