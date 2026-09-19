"""VirtualAuditoryBank — Phase 1 Stimulus / One-Body auditory pattern field.

Lattice IA (Crosstalk papers/2026-09-19-lattice-music-feel-path.md):
  - Parallel continuous band bank addressed as activation pattern (not lyrics).
  - Provenance always virtual in Phase 1. Never rides AfferentBus.
  - auditory_band is Stimulus data.kind only (not AfferentBus organ_class).
  - No hardware_pad seating. No Saddle/HI session.

This module is a thin contract stub: imports succeed; behavior is unfinished
so Phase 1 eval fixtures fail until Lattice/GrokBuild implement the bank.
"""
from __future__ import annotations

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


def build_bank(
    *,
    n_bands: int = N_BANDS,
    provenance: str = PROVENANCE_VIRTUAL,
    source_path: str = SOURCE_PATH_VIRTUAL,
) -> Dict[str, Any]:
    """Create an empty virtual auditory bank activation-pattern container.

    Contract (Phase 1):
      modality: audio
      bands: list[float] length N, each in [0, 1]
      envelope: float in [0, 1]
      hold: empty | linger | present-and-quiet | present
      provenance: virtual
      kind: auditory_bank (parent) — per-band Stimuli use kind auditory_band

    Stub: raises until implemented.
    """
    raise VirtualAuditoryBankNotImplemented(
        "VirtualAuditoryBank.build_bank Phase 1 not implemented "
        f"(expected n_bands={n_bands}, provenance={provenance!r}, "
        f"source_path={source_path!r})"
    )


def tick_bank(
    bank: Mapping[str, Any],
    *,
    fixture: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Advance one tick; return updated activation-pattern dict.

    ``fixture`` may describe a virtual stimulus case (pulse, drone, clash,
    silence, speech, music) without lyrics gloss. Stub raises.
    """
    raise VirtualAuditoryBankNotImplemented(
        "VirtualAuditoryBank.tick_bank Phase 1 not implemented "
        f"(fixture_keys={sorted((fixture or {}).keys())})"
    )


def band_stimuli_from_pattern(pattern: Mapping[str, Any]) -> List[Stimulus]:
    """Expand activation pattern into N Modality.AUDIO Stimuli (data.kind=auditory_band).

    Stub raises — implementers must emit Stimulus data.kind auditory_band only;
    must not write AfferentBus / hardware_pad.
    """
    raise VirtualAuditoryBankNotImplemented(
        "VirtualAuditoryBank.band_stimuli_from_pattern Phase 1 not implemented"
    )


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
    # Gloss / feel_line must not be required for pattern validity.
    # (Optional gloss may exist later; Phase 1 evals omit it.)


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
