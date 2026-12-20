"""Phase 1 VirtualAuditoryBank — real-hearing tests (Lattice, 2026-10-24).

Design: Crosstalk papers/2026-10-24-lattice-vab-real-hearing-design.md.

All audio is generated in-test (mono float PCM, 16 kHz, 50 ms hop). There are
no named fixture cases: the bank must compute every difference from sound.
Assert on Stimulus / activation-pattern shape only:
  bands[N=8] continuous [0,1], envelope, hold, contour, provenance=virtual
NOT feel_line prose. NOT AfferentBus. NOT hardware_pad. NOT ASR-as-feel.
No route label: routing is downstream.
"""
from __future__ import annotations

import random

import numpy as np
import pytest

from reflexkernel.types import Modality, Stimulus
import reflexkernel.perception.virtual_auditory_bank as vab

SR = 16000
HOP = 800  # 50 ms
FORBIDDEN_PATTERN_KEYS = {"feel_line", "gloss", "lyrics", "transcript", "route", "label"}


# ---------------------------------------------------------------- synthesis

def _t(seconds: float) -> np.ndarray:
    return np.arange(int(round(seconds * SR))) / SR


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x * x)))


def _at_rms(x: np.ndarray, rms: float) -> np.ndarray:
    return x * (rms / _rms(x))


def _harmonic_tone(f0: float, seconds: float, n_harm: int = 4) -> np.ndarray:
    t = _t(seconds)
    return sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, n_harm + 1))


def click_train(seconds: float = 3.0, rate_hz: float = 2.0) -> np.ndarray:
    x = np.zeros(int(seconds * SR))
    period = int(SR / rate_hz)
    for start in range(0, len(x), period):
        x[start : start + 16] = 0.8  # 1 ms click
    return x


def steady_tone(seconds: float = 3.0, f: float = 440.0, amp: float = 0.3) -> np.ndarray:
    return amp * np.sin(2 * np.pi * f * _t(seconds))


def dyad(f1: float, f2: float, seconds: float = 3.0, rms: float = 0.1) -> np.ndarray:
    return _at_rms(_harmonic_tone(f1, seconds) + _harmonic_tone(f2, seconds), rms)


A3, BB3, E4, CS4 = 220.0, 233.08, 329.63, 277.18


def formant_vowel_syllabic(seconds: float = 3.0, f0: float = 120.0, am_hz: float = 4.0) -> np.ndarray:
    """Additive /a/-like vowel (F1 700, F2 1220, F3 2600) with 4 Hz syllabic AM."""
    t = _t(seconds)
    formants = [(700.0, 110.0), (1220.0, 120.0), (2600.0, 160.0)]
    x = np.zeros_like(t)
    k = 1
    while k * f0 < 4000:
        f = k * f0
        gain = sum(1.0 / (1.0 + ((f - fc) / bw) ** 2) for fc, bw in formants)
        x += gain * np.sin(2 * np.pi * f * t + 0.3 * k)
        k += 1
    am = 0.5 * (1 - np.cos(2 * np.pi * am_hz * t))
    return _at_rms(x * am, 0.1)


def held_chord(seconds: float = 3.0) -> np.ndarray:
    return _at_rms(sum(_harmonic_tone(f, seconds, 5) for f in (A3, CS4, E4)), 0.1)


def frames(x: np.ndarray):
    n = len(x) // HOP
    for i in range(n):
        yield x[i * HOP : (i + 1) * HOP].astype(np.float64)


def run(x: np.ndarray, bank=None):
    bank = vab.build_bank() if bank is None else bank
    pats = [vab.tick_bank(bank, fr) for fr in frames(x)]
    return bank, pats


def contour(p, key):
    return float(p["contour"][key])


def settled(pats, skip_s: float = 1.0):
    return pats[int(skip_s * SR / HOP) :]


def _no_forbidden(p):
    for k in FORBIDDEN_PATTERN_KEYS:
        assert k not in p, f"pattern must not carry {k!r}"


# ---------------------------------------------------------------- contract

def test_build_bank_returns_virtual_activation_pattern_shape():
    bank = vab.build_bank(n_bands=vab.N_BANDS, provenance=vab.PROVENANCE_VIRTUAL)
    vab.assert_activation_pattern_contract(bank, n=vab.N_BANDS)
    assert bank["hold"] == vab.HOLD_EMPTY
    assert vab.N_BANDS == 8
    _no_forbidden(bank)


def test_band_stimuli_use_auditory_band_kind_not_afferent():
    _, pats = run(steady_tone(1.0))
    p = pats[-1]
    vab.assert_activation_pattern_contract(p, n=vab.N_BANDS)
    _no_forbidden(p)
    stimuli = vab.band_stimuli_from_pattern(p)
    assert len(stimuli) == vab.N_BANDS
    for i, s in enumerate(stimuli):
        assert isinstance(s, Stimulus)
        mod = s.modality.value if isinstance(s.modality, Modality) else str(s.modality)
        assert mod == Modality.AUDIO.value
        assert s.data.get("kind") == vab.KIND_AUDITORY_BAND
        assert int(s.data.get("band_index")) == i
        assert 0.0 <= float(s.data.get("value")) <= 1.0
        assert 0.0 <= float(s.confidence) <= 1.0
        assert s.data.get("provenance") == vab.PROVENANCE_VIRTUAL
        assert "organ_class" not in s.data
        assert s.data.get("stub_id") != "hardware_pad"
        for k in FORBIDDEN_PATTERN_KEYS:
            assert k not in s.data


# ---------------------------------------------------------------- hearing

def test_click_train_vs_steady_tone_envelope_variance():
    _, clicks = run(click_train())
    _, tone = run(steady_tone())
    v_click = vab.envelope_series_variance([p["envelope"] for p in settled(clicks)])
    v_tone = vab.envelope_series_variance([p["envelope"] for p in settled(tone)])
    print(f"envelope variance: click={v_click:.5f} tone={v_tone:.7f}")
    assert v_click > 1e-3
    assert v_click > 50 * max(v_tone, 1e-9)


def test_fifth_vs_minor_second_roughness_at_equal_rms():
    fifth, second = dyad(A3, E4), dyad(A3, BB3)
    assert abs(_rms(fifth) - _rms(second)) < 1e-9
    _, pf = run(fifth)
    _, ps = run(second)
    r_f = float(np.mean([contour(p, "roughness_10_40hz") for p in settled(pf)]))
    r_s = float(np.mean([contour(p, "roughness_10_40hz") for p in settled(ps)]))
    e_f = float(np.mean([vab.mean_energy(p) for p in settled(pf)]))
    e_s = float(np.mean([vab.mean_energy(p) for p in settled(ps)]))
    print(f"roughness: fifth={r_f:.4f} m2={r_s:.4f}; mean energy: fifth={e_f:.4f} m2={e_s:.4f}")
    assert r_s > 3.0 * r_f and r_s - r_f > 0.05
    # Roughness, not mean energy, is what separates them.
    rel_rough = (r_s - r_f) / max(r_s, r_f)
    rel_energy = abs(e_s - e_f) / max(e_s, e_f)
    assert rel_rough > 3.0 * rel_energy


def test_syllabic_vowel_vs_held_chord_modulation_3_6hz():
    _, pv = run(formant_vowel_syllabic())
    _, pc = run(held_chord())
    m_v = float(np.mean([contour(p, "syllabic_mod_3_6hz") for p in settled(pv)]))
    m_c = float(np.mean([contour(p, "syllabic_mod_3_6hz") for p in settled(pc)]))
    print(f"3-6 Hz modulation: vowel={m_v:.4f} chord={m_c:.4f}")
    assert m_v > 0.1
    assert m_v > 10.0 * max(m_c, 1e-6)
    for p in pv + pc:
        _no_forbidden(p)


def test_cut_to_silence_passes_linger_then_empty_within_3_tau():
    tau = 0.5
    bank = vab.build_bank(tau_linger=tau)
    _, loud = run(held_chord(1.5), bank)
    assert loud[-1]["hold"] == vab.HOLD_PRESENT
    _, quiet = run(np.zeros(int(3.0 * SR)), bank)
    holds = [p["hold"] for p in quiet]
    assert vab.HOLD_LINGER in holds, "cut must pass through linger"
    window = int(round(3 * tau * SR / HOP))  # frames within 3*tau_linger of offset
    assert holds[window] == vab.HOLD_EMPTY, holds
    first_empty = holds.index(vab.HOLD_EMPTY)
    assert all(h == vab.HOLD_EMPTY for h in holds[first_empty:])
    assert all(h in (vab.HOLD_LINGER, vab.HOLD_EMPTY) for h in holds)
    for p in quiet[first_empty:]:
        assert all(float(v) <= 0.02 for v in p["bands"])
        assert float(p["envelope"]) <= 0.02


def test_tau_linger_is_a_parameter():
    def first_empty(tau):
        bank = vab.build_bank(tau_linger=tau)
        run(held_chord(1.0), bank)
        _, q = run(np.zeros(int(4.0 * SR)), bank)
        return [p["hold"] for p in q].index(vab.HOLD_EMPTY)

    assert first_empty(1.0) > first_empty(0.25)


def test_blind_differences_hold_without_labels():
    rng = random.Random(1024)
    clips = []
    for seed in range(2):
        noise = np.random.default_rng(seed).normal(0, 1e-4, 3 * SR)
        clips += [
            ("click", click_train() + noise), ("tone", steady_tone() + noise),
            ("fifth", dyad(A3, E4) + noise), ("m2", dyad(A3, BB3) + noise),
            ("vowel", formant_vowel_syllabic() + noise), ("chord", held_chord() + noise),
        ]
    order = list(range(len(clips)))
    rng.shuffle(order)
    measured = {}
    for idx in order:  # bank sees only audio, in shuffled order
        _, pats = run(clips[idx][1])
        s = settled(pats)
        measured[idx] = (
            vab.envelope_series_variance([p["envelope"] for p in s]),
            float(np.mean([contour(p, "roughness_10_40hz") for p in s])),
            float(np.mean([contour(p, "syllabic_mod_3_6hz") for p in s])),
        )
    def top2(metric, pool):
        ranked = sorted(pool, key=lambda i: measured[i][metric], reverse=True)
        return {clips[i][0] for i in ranked[:2]}
    rhythmic = [i for i, c in enumerate(clips) if c[0] in ("click", "tone")]
    dyads = [i for i, c in enumerate(clips) if c[0] in ("fifth", "m2")]
    voiced = [i for i, c in enumerate(clips) if c[0] in ("vowel", "chord")]
    assert top2(0, rhythmic) == {"click"}
    assert top2(1, dyads) == {"m2"}
    assert top2(2, voiced) == {"vowel"}


def test_non_virtual_provenance_raises():
    with pytest.raises(ValueError):
        vab.build_bank(provenance="hardware")
    with pytest.raises(ValueError):
        vab.build_bank(source_path="hw:mic0")
    with pytest.raises(ValueError):
        vab.build_bank(source_path="")
    bank = vab.build_bank()
    with pytest.raises(ValueError):
        vab.tick_bank(bank, np.zeros(HOP), provenance="hardware")
    bank["provenance"] = "hardware"
    with pytest.raises(ValueError):
        vab.tick_bank(bank, np.zeros(HOP))


def test_bad_frame_raises():
    bank = vab.build_bank()
    with pytest.raises(ValueError):
        vab.tick_bank(bank, np.zeros(HOP + 1))
    with pytest.raises(ValueError):
        vab.tick_bank(bank, np.full(HOP, np.nan))


def test_confidence_is_salience_not_band_value():
    noise = np.random.default_rng(7).normal(0, 0.05, 4 * SR)
    _, pats = run(noise)
    p = pats[-1]
    stim = vab.band_stimuli_from_pattern(p)
    values = [float(s.data["value"]) for s in stim]
    confs = [float(s.confidence) for s in stim]
    print(f"steady noise: mean value={np.mean(values):.3f} mean confidence={np.mean(confs):.3f}")
    assert np.mean(values) > 0.4
    assert np.mean(confs) < 0.2, "steady bed is loud but not salient over its own floor"
    assert any(abs(v - c) > 0.1 for v, c in zip(values, confs))
    # A tone appearing over the bed is salient in its band.
    bank, _ = run(noise)
    _, onset = run(noise[:HOP * 4] + steady_tone(0.2, f=1000.0, amp=0.5), bank)
    st = vab.band_stimuli_from_pattern(onset[-1])
    assert max(float(s.confidence) for s in st) > 0.5


def test_fixed_reference_quieter_tone_gives_lower_bands():
    _, loud = run(steady_tone(1.0, amp=0.3))
    _, soft = run(steady_tone(1.0, amp=0.03))  # -20 dB
    bl, bs = np.array(loud[-1]["bands"]), np.array(soft[-1]["bands"])
    k = int(np.argmax(bl))
    print(f"-20 dB: band {k} loud={bl[k]:.3f} soft={bs[k]:.3f}; env {loud[-1]['envelope']:.3f}->{soft[-1]['envelope']:.3f}")
    assert bl[k] - bs[k] > 0.15
    assert float(loud[-1]["envelope"]) - float(soft[-1]["envelope"]) > 0.15
    assert vab.mean_energy(loud[-1]) > vab.mean_energy(soft[-1])
