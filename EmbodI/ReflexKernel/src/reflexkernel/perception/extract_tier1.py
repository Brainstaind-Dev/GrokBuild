"""
Deterministic tier-1 extract: raw hardware-shaped dict → Stimulus list.

No RNG. A given press always becomes the same stimuli.
Theater noise stays in VirtualSensorSimulator.read_all, not here.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..types import Modality, Stimulus


def _f(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    return v


def is_non_number(x: Any) -> bool:
    """True for NaN and +/-inf (R154: a non-number is not a reading). Values that do not parse are left on their old path."""
    try:
        return not math.isfinite(float(x))
    except (TypeError, ValueError, OverflowError):
        return False


def fsr_to_unit(x: Any) -> float | None:
    """Pad-Read / Tick-Door touch unit. Continuous [0, 1]. Never boolean. Never raw ADC/volts."""
    v = _f(x)
    if v is None:
        return None
    return max(0.0, min(1.0, v))


def extract_tier1(
    raw: Mapping[str, Any] | None,
    *,
    source: str = "hardware",
    fsr_threshold: float = 0.0,
    fsr_sites: Optional[Sequence[str]] = None,
) -> List[Stimulus]:
    """
    Turn a Virtual-shaped raw packet into kernel stimuli.

    `fsr[0] = 0.4` always yields a touch stimulus (threshold default 0).
    Empty / missing / all-zero FSR yields [] unless afterglow remains.
    Values are the continuous unit [0, 1] (soft vs hard are different numbers).
    Fast `value` + slow `afterglow` share that unit on the same Stimulus (no second Sensor).
    Out-of-range saturates; never a contact bit, never a raw volts/ADC leak.
    """
    if not raw:
        return []
    out: List[Stimulus] = []
    fsr = raw.get("fsr") or []
    if not isinstance(fsr, (list, tuple)):
        fsr = []
    glow_raw = raw.get("afterglow")
    glow0 = None if is_non_number(glow_raw) else fsr_to_unit(glow_raw)  # a +/-inf glow is not a lingering touch
    glows_raw = raw.get("afterglows")
    glows_seq = glows_raw if isinstance(glows_raw, (list, tuple)) else None
    for i, val in enumerate(fsr):
        if is_non_number(val):
            continue  # R154: NaN and +/-inf are not a touch; never a full press, never quiet
        v = fsr_to_unit(val)
        if v is None:
            continue
        if glows_seq is not None and i < len(glows_seq):
            gr = glows_seq[i]
            glow_i = None if is_non_number(gr) else fsr_to_unit(gr)
        elif i == 0:
            glow_i = glow0
        else:
            glow_i = None
        glow = glow_i if glow_i is not None else 0.0
        if v > fsr_threshold or glow > fsr_threshold:
            zone: Optional[str] = None
            if fsr_sites is not None:
                if i < len(fsr_sites) and fsr_sites[i]:
                    zone = str(fsr_sites[i])
            elif i == 0:
                zone = "torso_front"
            data: Dict[str, Any] = {
                "type": "fsr",
                "channel": i,
                "value": v,
                "kind": "pressure",
                "source_path": "physical",
                **({"zone": zone} if zone else {}),
            }
            if i == 0 or glows_seq is not None:
                data["afterglow"] = glow if glow_i is not None else v
            out.append(
                Stimulus(
                    modality=Modality.TOUCH,
                    data=data,
                    confidence=max(v, glow),
                    source=source,
                )
            )
    return out
