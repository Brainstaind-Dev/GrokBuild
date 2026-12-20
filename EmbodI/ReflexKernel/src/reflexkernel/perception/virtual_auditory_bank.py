"""VirtualAuditoryBank — Phase 1 Stimulus / One-Body auditory pattern field.

Real hearing (Crosstalk papers/2026-10-24-lattice-vab-real-hearing-design.md):
  - tick_bank(bank, frame) takes one mono float PCM frame (16 kHz, 50 ms hop).
  - 8 log-spaced bands, 80 Hz-8 kHz, log-compressed against ONE fixed reference
    (full-scale = 0 dB); never normalized per clip.
  - Broadband envelope follower, ~10 ms attack / ~150 ms release.
  - Hold is computed: present / present-and-quiet / linger (within
    3*tau_linger of offset, per Q6) / empty.
  - Contour descriptor, no route label: 3-6 Hz syllabic modulation and in-band
    10-40 Hz roughness. Routing is downstream.
  - Provenance always virtual; non-virtual raises. Never rides AfferentBus.
  - auditory_band is Stimulus data.kind only (never an organ_class). No hardware_pad.

The DSP lives in auditory_bank_core (shared with the hardware ICS-43434 adapter).
This module keeps the virtual-only public API: _check_virtual still rejects any
non-virtual provenance or source_path before the core is reached.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from ..types import Stimulus
from . import auditory_bank_core as _core
from .auditory_bank_core import (  # noqa: F401  (re-exported public API)
    ATTACK_S,
    DB_RANGE,
    ENV_RATE,
    F_HI,
    F_LO,
    FLOOR_DB,
    HOLD_EMPTY,
    HOLD_LINGER,
    HOLD_PRESENT,
    HOLD_PRESENT_AND_QUIET,
    HOLD_VALUES,
    HOP,
    KIND_AUDITORY_BAND,
    KIND_AUDITORY_BANK,
    N_BANDS,
    NOISE_FLOOR_RISE_S,
    PROVENANCE_VIRTUAL,
    RELEASE_S,
    ROUGH_WIN,
    SALIENCE_RANGE_DB,
    SAMPLE_RATE,
    SOURCE_PATH_VIRTUAL,
    SYLL_WIN_S,
    TAU_LINGER_DEFAULT,
    THETA_ON,
    VirtualAuditoryBankNotImplemented,
    _clamp01,
    _db,
    _db_to_unit,
    _follow,
    _mod_depth,
    _roughness,
    band_edges,
    envelope_series_variance,
    mean_energy,
)

_FORBIDDEN = _core._FORBIDDEN


def _check_virtual(provenance: Any, source_path: Any) -> None:
    if provenance != PROVENANCE_VIRTUAL:
        raise ValueError(f"VirtualAuditoryBank is virtual-only; got provenance={provenance!r}")
    if not isinstance(source_path, str) or not (
        source_path == SOURCE_PATH_VIRTUAL or source_path.startswith(SOURCE_PATH_VIRTUAL + ":")
    ):
        raise ValueError(f"source_path must be 'virtual' or 'virtual:<name>', got {source_path!r}")


def build_bank(
    *,
    n_bands: int = N_BANDS,
    provenance: str = PROVENANCE_VIRTUAL,
    source_path: str = SOURCE_PATH_VIRTUAL,
    tau_linger: float = TAU_LINGER_DEFAULT,
) -> Dict[str, Any]:
    """Create an empty virtual bank; the dict is itself a valid (silent) pattern."""
    _check_virtual(provenance, source_path)
    return _core.build_bank(
        n_bands=n_bands, provenance=provenance, source_path=source_path, tau_linger=tau_linger
    )


def tick_bank(
    bank: Dict[str, Any],
    frame: Any,
    *,
    provenance: str = PROVENANCE_VIRTUAL,
) -> Dict[str, Any]:
    """Hear one 50 ms mono PCM frame; update bank in place; return the pattern."""
    _check_virtual(provenance, bank.get("source_path"))
    _check_virtual(bank.get("provenance"), bank.get("source_path"))
    return _core.tick_bank(bank, frame, provenance=provenance)


def band_stimuli_from_pattern(pattern: Mapping[str, Any]) -> List[Stimulus]:
    """Expand a virtual pattern into N Modality.AUDIO Stimuli (data.kind=auditory_band)."""
    assert_activation_pattern_contract(pattern, n=len(pattern.get("bands") or []) or N_BANDS)
    out = _core.band_stimuli_from_pattern(pattern)
    for s in out:
        s.source = "virtual_auditory_bank"
    return out


def assert_activation_pattern_contract(pattern: Mapping[str, Any], *, n: int = N_BANDS) -> None:
    """Pure contract checker (no feel_line prose, no route label); virtual-only."""
    if isinstance(pattern, Mapping) and pattern.get("provenance") != PROVENANCE_VIRTUAL:
        raise AssertionError(
            f"provenance must be {PROVENANCE_VIRTUAL!r}, got {pattern.get('provenance')!r}"
        )
    _core.assert_activation_pattern_contract(pattern, n=n)


