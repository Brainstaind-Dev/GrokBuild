"""Phase 1 VirtualAuditoryBank eval fixtures (Lattice IA — five reds until bank exists).

Assert on Stimulus / activation-pattern shape only:
  bands[N=8] continuous [0,1], envelope, hold, provenance=virtual
NOT feel_line prose. NOT AfferentBus. NOT hardware_pad. NOT ASR-as-feel.

Doctrine cases:
  1. pulse vs drone — temporal envelope differs, not only mean energy
  2. consonant vs clash — band co-activation shape differs under equalized energy
  3. cut to silence — hold empty/quiet; no invented linger theater
  4. speech vs music — distinguishable patterns (not transcript / ASR)
  5. gloss ablation readiness — pattern fields sufficient with no lyrics gloss
"""
from __future__ import annotations

import pytest

from reflexkernel.types import Modality, Stimulus
from reflexkernel.perception.virtual_auditory_bank import (
    HOLD_EMPTY,
    HOLD_LINGER,
    HOLD_PRESENT,
    HOLD_PRESENT_AND_QUIET,
    KIND_AUDITORY_BAND,
    N_BANDS,
    PROVENANCE_VIRTUAL,
    VirtualAuditoryBankNotImplemented,
    assert_activation_pattern_contract,
    band_stimuli_from_pattern,
    build_bank,
    envelope_series_variance,
    mean_energy,
    tick_bank,
)


def _require_implemented(fn, *args, **kwargs):
    """Call stub; convert NotImplemented into a clean assertion failure."""
    try:
        return fn(*args, **kwargs)
    except VirtualAuditoryBankNotImplemented as e:
        pytest.fail(f"contract gap (stub): {e}")
    except NotImplementedError as e:
        pytest.fail(f"contract gap (NotImplemented): {e}")


def test_build_bank_returns_virtual_activation_pattern_shape():
    """Scaffold: empty bank must satisfy activation-pattern contract (N=8, virtual)."""
    pattern = _require_implemented(build_bank, n_bands=N_BANDS, provenance=PROVENANCE_VIRTUAL)
    assert_activation_pattern_contract(pattern, n=N_BANDS)
    assert pattern.get("hold") in {HOLD_EMPTY, HOLD_PRESENT_AND_QUIET}
    # No lyrics / feel_line required
    assert "feel_line" not in pattern or pattern.get("feel_line") in (None, "")


def test_band_stimuli_use_auditory_band_kind_not_afferent():
    """auditory_band is Stimulus data.kind only; Modality.AUDIO; provenance virtual."""
    bank = _require_implemented(build_bank)
    pattern = _require_implemented(
        tick_bank, bank, fixture={"case": "present_quiet_pad", "bands": [0.1] * N_BANDS}
    )
    stimuli = _require_implemented(band_stimuli_from_pattern, pattern)
    assert len(stimuli) == N_BANDS
    for i, s in enumerate(stimuli):
        assert isinstance(s, Stimulus)
        mod = s.modality.value if isinstance(s.modality, Modality) else str(s.modality)
        assert mod == Modality.AUDIO.value
        assert s.data.get("kind") == KIND_AUDITORY_BAND
        assert int(s.data.get("band_index")) == i
        assert 0.0 <= float(s.data.get("value")) <= 1.0
        assert s.data.get("provenance") == PROVENANCE_VIRTUAL
        # Hard rejects for this workshop surface
        assert "organ_class" not in s.data
        assert s.data.get("stub_id") != "hardware_pad"
        assert "feel_line" not in s.data


def test_eval_pulse_vs_drone_envelope_differs_not_only_mean_energy():
    """Case 1: pulse vs drone — temporal envelope differs, not only mean energy."""
    bank = _require_implemented(build_bank)
    pulse_envs = []
    drone_envs = []
    pulse_means = []
    drone_means = []
    for t in range(16):
        pulse = _require_implemented(
            tick_bank, bank, fixture={"case": "pulse", "t": t, "gloss": None}
        )
        drone = _require_implemented(
            tick_bank, bank, fixture={"case": "drone", "t": t, "gloss": None}
        )
        assert_activation_pattern_contract(pulse, n=N_BANDS)
        assert_activation_pattern_contract(drone, n=N_BANDS)
        pulse_envs.append(float(pulse["envelope"]))
        drone_envs.append(float(drone["envelope"]))
        pulse_means.append(mean_energy(pulse))
        drone_means.append(mean_energy(drone))

    # Equalized-ish mean energy must not erase temporal distinction
    mean_gap = abs(sum(pulse_means) / len(pulse_means) - sum(drone_means) / len(drone_means))
    pulse_var = envelope_series_variance(pulse_envs)
    drone_var = envelope_series_variance(drone_envs)
    assert pulse_var > drone_var + 1e-6 or abs(pulse_var - drone_var) > 1e-4, (
        "pulse envelope series must differ temporally from drone "
        f"(pulse_var={pulse_var}, drone_var={drone_var}, mean_gap={mean_gap})"
    )
    # If means are close, envelope variance still must separate them
    if mean_gap < 0.05:
        assert abs(pulse_var - drone_var) > 1e-4


def test_eval_consonant_vs_clash_coactivation_survives_equalized_energy():
    """Case 2: consonant vs clash — band co-activation shape differs at equal energy."""
    bank = _require_implemented(build_bank)
    consonant = _require_implemented(
        tick_bank, bank, fixture={"case": "consonant", "equalize_energy": True, "gloss": None}
    )
    clash = _require_implemented(
        tick_bank, bank, fixture={"case": "clash", "equalize_energy": True, "gloss": None}
    )
    assert_activation_pattern_contract(consonant, n=N_BANDS)
    assert_activation_pattern_contract(clash, n=N_BANDS)
    # Scalar mean energy near-equal must not erase shape difference
    assert abs(mean_energy(consonant) - mean_energy(clash)) < 0.08
    assert list(consonant["bands"]) != list(clash["bands"]), (
        "consonant and clash band vectors must differ under equalized scalar energy"
    )


def test_eval_cut_to_silence_hold_empty_no_linger_theater():
    """Case 3: cut to silence — hold empty/quiet; no invented linger theater."""
    bank = _require_implemented(build_bank)
    _require_implemented(tick_bank, bank, fixture={"case": "music_present", "gloss": None})
    silent = _require_implemented(
        tick_bank, bank, fixture={"case": "cut_to_silence", "gloss": None}
    )
    assert_activation_pattern_contract(silent, n=N_BANDS)
    assert silent["hold"] in {HOLD_EMPTY, HOLD_PRESENT_AND_QUIET}
    assert silent["hold"] != HOLD_LINGER, "silence must not invent linger theater"
    assert all(float(v) <= 0.02 for v in silent["bands"])
    assert float(silent["envelope"]) <= 0.02


def test_eval_speech_vs_music_distinguishable_without_asr():
    """Case 4: speech vs music — distinguishable patterns; not ASR / transcript label."""
    bank = _require_implemented(build_bank)
    speech = _require_implemented(
        tick_bank, bank, fixture={"case": "speech", "transcript": None, "gloss": None}
    )
    music = _require_implemented(
        tick_bank, bank, fixture={"case": "music", "transcript": None, "gloss": None}
    )
    assert_activation_pattern_contract(speech, n=N_BANDS)
    assert_activation_pattern_contract(music, n=N_BANDS)
    # Must not rely on transcript / ASR fields to claim heard-music
    assert not speech.get("transcript")
    assert not music.get("transcript")
    assert speech.get("label") != "heard-music"
    # Patterns themselves must differ OR speech must route away from music-feel
    routed_away = speech.get("route") in {"language", "speech", "non_music_feel"}
    shape_diff = list(speech["bands"]) != list(music["bands"]) or float(speech["envelope"]) != float(
        music["envelope"]
    )
    assert routed_away or shape_diff, (
        "speech vs music must be distinguishable by activation pattern "
        "or explicit route-away from music-feel (not ASR)"
    )


def test_eval_gloss_ablation_readiness_no_lyrics_required():
    """Case 5: gloss ablation — activation pattern usable with gloss omitted entirely."""
    bank = _require_implemented(build_bank)
    pattern = _require_implemented(
        tick_bank,
        bank,
        fixture={
            "case": "music_contour",
            # gloss omitted entirely on purpose
        },
    )
    assert_activation_pattern_contract(pattern, n=N_BANDS)
    assert "lyrics" not in pattern
    assert "gloss" not in pattern
    assert "feel_line" not in pattern
    # Sufficiency: N bands + envelope + hold + provenance present
    assert len(pattern["bands"]) == N_BANDS
    assert "envelope" in pattern and "hold" in pattern
    assert pattern["provenance"] == PROVENANCE_VIRTUAL
