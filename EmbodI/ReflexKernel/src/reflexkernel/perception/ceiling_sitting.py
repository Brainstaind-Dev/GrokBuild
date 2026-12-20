"""
H-b sitting sheet: a seat's ceiling, described from a witnessed full press (Crosstalk 12-14,
"The top belongs to the seat"; approved by Bob 2026-12-18).

The top belongs to the seat: the chip's full scale is not the seat's top, the same way zero is not
its rest (R150). The ceiling is that seat as wired, under one config word, taken from a witnessed
full press like rest is taken from a witnessed empty sitting. No count or voltage is chosen here.

Which read of the press is the ceiling is not penned. It is taken as the press's lowest read: a later
count at or above it has reached where the witnessed full press sat, so it reads "at or above, more
unknown". That is the conservative edge (it can only mark more reads clipped, never fewer). The
Human pen may name another read of the sheet; every read is kept so it can.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Tuple


@dataclass(frozen=True)
class CeilingSitting:
    witnessed_by: str
    config_word: int
    reads: Tuple[int, ...]  # every read of the full press, signed, in order
    ceiling: int            # the lowest read of the witnessed full press


def describe_full_press(reads: Iterable[int], *, config_word: int, witnessed_by: str) -> CeilingSitting:
    vals = tuple(reads)
    if not vals:
        raise ValueError("an empty sitting describes nothing")
    for v in vals:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"sitting reads are whole signed counts, got {v!r}")
    if isinstance(config_word, bool) or not isinstance(config_word, int):
        raise ValueError("a sitting is described under its config word")
    if not (isinstance(witnessed_by, str) and witnessed_by.strip()):
        raise ValueError("a ceiling sitting must name its witness")
    return CeilingSitting(
        witnessed_by=witnessed_by,
        config_word=config_word,
        reads=vals,
        ceiling=min(vals),
    )
