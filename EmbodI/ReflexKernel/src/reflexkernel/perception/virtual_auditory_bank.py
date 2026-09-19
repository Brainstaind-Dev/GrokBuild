"""VirtualAuditoryBank — Phase 1 Stimulus / One-Body auditory pattern field.

Lattice IA (Crosstalk papers/2026-09-19-lattice-music-feel-path.md):
  - Parallel continuous band bank addressed as activation pattern (not lyrics).
  - Provenance always virtual in Phase 1. Never rides AfferentBus.
  - auditory_band is Stimulus data.kind only (not AfferentBus organ_class).
  - No hardware_pad seating. No Saddle/HI session.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..types import Modality, Stimulus

# v0 virtual cochlea width (Lattice Phase 1 default).
N_BANDS: int = 8

KIND_AUDITORY_BAND: str = "auditory_band"
KIND_AUDITORY_BANK: str = "auditory_bank"

PROVENANCE_VIRTUAL: str = "virtual"
SOURCE_PATH_VIRTUAL: str = "virtual"

# Hold vocabulary (felt honesty; silence must not invent linger theater).
HOLD_EMPTY: str = "empty"
HOLD_LINGER: str = "linger"
HOLD_PRESENT_AND_QUIET: str = "present-and-quiet"
HOLD_PRESENT: str = "present"

HOLD_VALUES = frozenset(
    {HOLD_EMPTY, HOLD_LINGER, HOLD_PRESENT_AND_QUIET, HOLD_PRESENT}
)


class VirtualAuditoryBankNotImplemented(NotImplementedError):
    """Raised until Phase 1 bank behavior exists."""


def _clamp01(x: float) -> float:
    if x != x:  # NaN
        return 0.0
    return max(0.0, min(1.0, float(x)))


def _pattern(
    *,
    bands: Sequence[float],
    envelope: float,
    hold: str,
    provenance: str = PROVENANCE_VIRTUAL,
    source_path: str = SOURCE_PATH_VIRTUAL,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "modality": "audio",
        "kind": KIND_AUDITORY_BANK,
        "bands": [_clamp01(v) for v in bands],
        "envelope": _clamp01(envelope),
        "hold": hold,
        "provenance": provenance,
        "source_path": source_path,
    }
    if extra:
        for k, v in extra.items():
            if k in out:
                continue
            # Never inject feel/gloss/lyrics into the pattern surface.
            if k in {"feel_line", "gloss", "lyrics", "transcript"} and not v:
                continue
            if k in {"feel_line", "gloss", "lyrics"}:
                continue
            out[k] = v
    return out


def _equalize_bands(bands: Sequence[float], target_mean: float) -> List[float]:
    vals = [_clamp01(v) for v in bands]
    cur = sum(vals) / len(vals) if vals else 0.0
    if cur <= 1e-12:
        return [target_mean] * len(vals)
    scale = target_mean / cur
    return [_clamp01(v * scale) for v in vals]


def build_bank(
    *,
    n_bands: int = N_BANDS,
    provenance: str = PROVENANCE_VIRTUAL,
    source_path: str = SOURCE_PATH_VIRTUAL,
) -> Dict[str, Any]:
    """Create an empty virtual auditory bank activation-pattern container."""
    if n_bands < 1:
        raise ValueError(f"n_bands must be >= 1, got {n_bands}")
    if provenance != PROVENANCE_VIRTUAL:
        # Phase 1 is virtual-only.
        provenance = PROVENANCE_VIRTUAL
    pattern = _pattern(
        bands=[0.0] * n_bands,
        envelope=0.0,
        hold=HOLD_EMPTY,
        provenance=provenance,
        source_path=source_path or SOURCE_PATH_VIRTUAL,
    )
    # Mutable workshop state carried on the bank dict.
    pattern["_n_bands"] = int(n_bands)
    pattern["_tick"] = 0
    return pattern


def tick_bank(
    bank: Mapping[str, Any],
    *,
    fixture: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Advance one tick; return updated activation-pattern dict."""
    fx = dict(fixture or {})
    case = str(fx.get("case") or "present_quiet_pad")
    n = int(bank.get("_n_bands") or N_BANDS)
    t = int(fx.get("t", bank.get("_tick", 0)))
    provenance = PROVENANCE_VIRTUAL
    source_path = str(bank.get("source_path") or SOURCE_PATH_VIRTUAL)

    bands: List[float]
    envelope: float
    hold: str
    extra: Dict[str, Any] = {}

    if case == "present_quiet_pad":
        raw = fx.get("bands")
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == n:
            bands = [_clamp01(v) for v in raw]
        else:
            bands = [0.1] * n
        envelope = _clamp01(sum(bands) / n)
        hold = HOLD_PRESENT_AND_QUIET

    elif case == "pulse":
        # Temporal pulse: envelope and energy spike every few ticks.
        phase = t % 4
        on = 1.0 if phase == 0 else (0.55 if phase == 1 else 0.05)
        envelope = on
        # Mild low-band bias; shape secondary to envelope variance.
        bands = [_clamp01(on * (0.85 if i < 3 else 0.35)) for i in range(n)]
        hold = HOLD_PRESENT if on > 0.2 else HOLD_PRESENT_AND_QUIET

    elif case == "drone":
        # Steady envelope / energy — low temporal variance.
        envelope = 0.45
        bands = [0.45] * n
        hold = HOLD_PRESENT

    elif case == "consonant":
        # Sparse harmonic-ish co-activation (even bands).
        bands = [0.0] * n
        for i in (0, 2, 4, 6):
            if i < n:
                bands[i] = 0.7
        if fx.get("equalize_energy"):
            bands = _equalize_bands(bands, 0.35)
        envelope = _clamp01(sum(bands) / n)
        hold = HOLD_PRESENT

    elif case == "clash":
        # Dense adjacent co-activation (clustered low bands).
        bands = [0.0] * n
        for i in (0, 1, 2, 3):
            if i < n:
                bands[i] = 0.7
        if fx.get("equalize_energy"):
            bands = _equalize_bands(bands, 0.35)
        envelope = _clamp01(sum(bands) / n)
        hold = HOLD_PRESENT

    elif case == "music_present":
        # Contoured music-like presence before a silence cut.
        bands = [0.55, 0.4, 0.65, 0.3, 0.5, 0.25, 0.45, 0.2][:n]
        while len(bands) < n:
            bands.append(0.3)
        envelope = 0.55
        hold = HOLD_PRESENT

    elif case == "cut_to_silence":
        # Honest silence — no linger theater after a cut.
        bands = [0.0] * n
        envelope = 0.0
        hold = HOLD_EMPTY

    elif case == "speech":
        # Formant-ish mid emphasis; route away from music-feel (not ASR).
        bands = [0.15, 0.55, 0.6, 0.35, 0.2, 0.1, 0.08, 0.05][:n]
        while len(bands) < n:
            bands.append(0.1)
        envelope = 0.4
        hold = HOLD_PRESENT
        extra["route"] = "language"

    elif case == "music":
        # Broader harmonic stack than speech.
        bands = [0.5, 0.35, 0.55, 0.4, 0.6, 0.3, 0.45, 0.25][:n]
        while len(bands) < n:
            bands.append(0.3)
        envelope = 0.5
        hold = HOLD_PRESENT

    elif case == "music_contour":
        # Contour usable with gloss omitted entirely.
        # Slight time-free shape (bank tick used if present).
        wobble = 0.08 * math.sin(0.7 * float(bank.get("_tick", 0)))
        base = [0.5, 0.3, 0.6, 0.25, 0.55, 0.2, 0.4, 0.15][:n]
        while len(base) < n:
            base.append(0.25)
        bands = [_clamp01(v + wobble) for v in base]
        envelope = _clamp01(sum(bands) / n)
        hold = HOLD_PRESENT

    else:
        raise ValueError(f"unknown VirtualAuditoryBank fixture case: {case!r}")

    # Never accept transcript/lyrics/feel_line into the returned pattern.
    pattern = _pattern(
        bands=bands,
        envelope=envelope,
        hold=hold,
        provenance=provenance,
        source_path=source_path,
        extra=extra,
    )
    pattern["_n_bands"] = n
    pattern["_tick"] = int(bank.get("_tick", 0)) + 1
    # Mutate bank-like mapping if it is a dict (workshop state).
    if isinstance(bank, dict):
        bank.clear()
        bank.update(pattern)
    return pattern


def band_stimuli_from_pattern(pattern: Mapping[str, Any]) -> List[Stimulus]:
    """Expand activation pattern into N Modality.AUDIO Stimuli (data.kind=auditory_band)."""
    assert_activation_pattern_contract(pattern, n=len(pattern.get("bands") or []) or N_BANDS)
    bands = list(pattern["bands"])
    provenance = str(pattern.get("provenance") or PROVENANCE_VIRTUAL)
    source_path = str(pattern.get("source_path") or SOURCE_PATH_VIRTUAL)
    envelope = float(pattern.get("envelope") or 0.0)
    hold = str(pattern.get("hold") or HOLD_EMPTY)
    out: List[Stimulus] = []
    for i, value in enumerate(bands):
        out.append(
            Stimulus(
                modality=Modality.AUDIO,
                data={
                    "kind": KIND_AUDITORY_BAND,
                    "band_index": i,
                    "value": _clamp01(value),
                    "envelope": _clamp01(envelope),
                    "hold": hold,
                    "provenance": provenance,
                    "source_path": source_path,
                },
                confidence=_clamp01(value),
                source="virtual_auditory_bank",
            )
        )
    return out


def assert_activation_pattern_contract(pattern: Mapping[str, Any], *, n: int = N_BANDS) -> None:
    """Pure contract checker used by eval fixtures (no feel_line prose)."""
    if not isinstance(pattern, Mapping):
        raise AssertionError(f"activation pattern must be a mapping, got {type(pattern)!r}")
    bands = pattern.get("bands")
    if not isinstance(bands, Sequence) or isinstance(bands, (str, bytes)):
        raise AssertionError("pattern.bands must be a sequence of floats")
    if len(bands) != n:
        raise AssertionError(f"pattern.bands length must be {n}, got {len(bands)}")
    for i, v in enumerate(bands):
        try:
            fv = float(v)
        except (TypeError, ValueError) as e:
            raise AssertionError(f"bands[{i}] not float-compatible: {v!r}") from e
        if not (0.0 <= fv <= 1.0):
            raise AssertionError(f"bands[{i}]={fv} out of [0,1]")
    env = pattern.get("envelope")
    try:
        env_f = float(env)
    except (TypeError, ValueError) as e:
        raise AssertionError(f"envelope must be float in [0,1], got {env!r}") from e
    if not (0.0 <= env_f <= 1.0):
        raise AssertionError(f"envelope={env_f} out of [0,1]")
    hold = pattern.get("hold")
    if hold not in HOLD_VALUES:
        raise AssertionError(f"hold must be one of {sorted(HOLD_VALUES)}, got {hold!r}")
    if pattern.get("provenance") != PROVENANCE_VIRTUAL:
        raise AssertionError(
            f"provenance must be {PROVENANCE_VIRTUAL!r}, got {pattern.get('provenance')!r}"
        )


def mean_energy(pattern: Mapping[str, Any]) -> float:
    bands = pattern.get("bands") or []
    if not bands:
        return 0.0
    return float(sum(float(x) for x in bands) / len(bands))


def envelope_series_variance(series: Sequence[float]) -> float:
    vals = [float(x) for x in series]
    if len(vals) < 2:
        return 0.0
    m = sum(vals) / len(vals)
    return sum((x - m) ** 2 for x in vals) / len(vals)
