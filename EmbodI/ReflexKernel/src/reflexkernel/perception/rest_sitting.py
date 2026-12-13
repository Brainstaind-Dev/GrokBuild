"""
R150 sitting sheet: a seat's rest, described from a witnessed empty sitting (Crosstalk 12-11,
R149-R150; sheet fields per "Adds to the 12-10 sitting sheet").

Rest is the seat's own centre and spread, of that seat as wired, under one config word. Zero is
never assumed to be rest. Every read is kept signed and unclamped. No band, threshold, window or
count is chosen here; the only test is exact: a sitting whose reads are all one value has no spread,
so its texture is MISSING_UNKNOWN (never rest or calm). R151 (how rest is felt) is not here.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Tuple


class RestTexture(str, Enum):
    PRESENT = "PRESENT"                  # the empty line moved: a living rest
    MISSING_UNKNOWN = "MISSING_UNKNOWN"  # one value repeated: stuck or flat, unknown


@dataclass(frozen=True)
class RestSitting:
    witnessed_by: str
    config_word: int
    reads: Tuple[int, ...]               # every read, signed, in order
    n: int
    mean: float                          # centre
    sd: float                            # spread (population SD of the reads)
    minimum: int
    maximum: int
    histogram: Tuple[Tuple[int, int], ...]  # (count value, how many), ascending, full
    below_zero: int
    at_zero: int
    above_zero: int
    mean_if_clamped: float               # what a clamp at 0 would have reported instead
    texture: RestTexture


def describe_sitting(reads: Iterable[int], *, config_word: int, witnessed_by: str) -> RestSitting:
    vals = tuple(reads)
    if not vals:
        raise ValueError("an empty sitting describes nothing")
    for v in vals:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"sitting reads are whole signed counts, got {v!r}")
    if isinstance(config_word, bool) or not isinstance(config_word, int):
        raise ValueError("a sitting is described under its config word")
    if not (isinstance(witnessed_by, str) and witnessed_by.strip()):
        raise ValueError("a rest sitting must name its witness")
    sd = statistics.pstdev(vals)
    return RestSitting(
        witnessed_by=witnessed_by,
        config_word=config_word,
        reads=vals,
        n=len(vals),
        mean=statistics.fmean(vals),
        sd=sd,
        minimum=min(vals),
        maximum=max(vals),
        histogram=tuple(sorted(Counter(vals).items())),
        below_zero=sum(1 for v in vals if v < 0),
        at_zero=sum(1 for v in vals if v == 0),
        above_zero=sum(1 for v in vals if v > 0),
        mean_if_clamped=statistics.fmean(max(0, v) for v in vals),
        texture=RestTexture.MISSING_UNKNOWN if min(vals) == max(vals) else RestTexture.PRESENT,
    )
