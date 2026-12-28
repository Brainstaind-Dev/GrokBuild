"""AuditoryBankCore - shared pure DSP core for auditory pattern banks.

One DSP path, two honest stamps ("fake is not flesh"):
  - VirtualAuditoryBank (virtual_auditory_bank.py) wraps this core and stays
    strictly provenance="virtual" with source_path "virtual" / "virtual:<name>".
  - The ICS-43434 capture adapter (ics43434_adapter.py) calls this core with
    provenance="hardware" and source_path "hw:ics43434_<channel>".

The math, constants and pattern shape are exactly those of the Phase 1
VirtualAuditoryBank (moved here unchanged); only the provenance stamp is
now explicit and validated against PROVENANCE_SOURCE_RULES.
Never rides AfferentBus. auditory_band is Stimulus data.kind only.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import numpy as np

from ..types import Modality, Stimulus

N_BANDS: int = 8
SAMPLE_RATE: int = 16000
HOP: int = 800  # 50 ms
F_LO: float = 80.0
F_HI: float = 8000.0

KIND_AUDITORY_BAND: str = "auditory_band"
KIND_AUDITORY_BANK: str = "auditory_bank"
PROVENANCE_VIRTUAL: str = "virtual"
SOURCE_PATH_VIRTUAL: str = "virtual"
PROVENANCE_HARDWARE: str = "hardware"
SOURCE_PATH_HARDWARE_PREFIX: str = "hw:"

# Stimulus.source per provenance: hardware audio is never labeled virtual.
STIMULUS_SOURCE_VIRTUAL: str = "virtual_auditory_bank"
STIMULUS_SOURCE_HARDWARE: str = "hardware_auditory_bank"
STIMULUS_SOURCE_BY_PROVENANCE: Dict[str, str] = {
    PROVENANCE_VIRTUAL: STIMULUS_SOURCE_VIRTUAL,
    PROVENANCE_HARDWARE: STIMULUS_SOURCE_HARDWARE,
}


def _virtual_source_ok(source_path: Any) -> bool:
    return isinstance(source_path, str) and (
        source_path == SOURCE_PATH_VIRTUAL or source_path.startswith(SOURCE_PATH_VIRTUAL + ":")
    )


def _hardware_source_ok(source_path: Any) -> bool:
    return (
        isinstance(source_path, str)
        and source_path.startswith(SOURCE_PATH_HARDWARE_PREFIX)
        and len(source_path) > len(SOURCE_PATH_HARDWARE_PREFIX)
    )


# provenance -> predicate on source_path. Closed set: anything else is rejected.
PROVENANCE_SOURCE_RULES: Dict[str, Any] = {
    PROVENANCE_VIRTUAL: _virtual_source_ok,
    PROVENANCE_HARDWARE: _hardware_source_ok,
}

HOLD_EMPTY: str = "empty"
HOLD_LINGER: str = "linger"
HOLD_PRESENT_AND_QUIET: str = "present-and-quiet"
HOLD_PRESENT: str = "present"
HOLD_VALUES = frozenset({HOLD_EMPTY, HOLD_LINGER, HOLD_PRESENT_AND_QUIET, HOLD_PRESENT})

# Fixed reference: 0 dBFS -> 1.0, DB_RANGE below -> 0.0.
DB_RANGE: float = 80.0
# H-l pinned by Bob 2026-12-28. FLOOR_DB from the witnessed 30 s quiet-room sitting on
# stereo ICS-43434 (plughw:2,0): mono hop RMS P50 -71.92 dBFS, P99 -66.48 dBFS.
FLOOR_DB: float = -65.0  # frame level below this = no sound (offset)
# THETA_ON from the witnessed 15 s normal-voice capture: speech envelope P50 0.300, max 0.407.
THETA_ON: float = 0.28  # envelope value for "present" (= -57.6 dBFS peak envelope)
TAU_LINGER_DEFAULT: float = 0.5
ATTACK_S: float = 0.010
RELEASE_S: float = 0.150
SALIENCE_RANGE_DB: float = 30.0
NOISE_FLOOR_RISE_S: float = 1.0
ROUGH_WIN: int = 6400  # 400 ms of samples for in-band beating
ENV_RATE: int = 200  # envelope history sample rate (Hz)
SYLL_WIN_S: float = 1.0

# H-p: vocal fundamental lag range for voicing periodicity (16 kHz).
VOICING_F0_LO_HZ: float = 80.0
VOICING_F0_HI_HZ: float = 400.0
VOICING_LAG_MIN: int = int(round(SAMPLE_RATE / VOICING_F0_HI_HZ))  # 40 samples
VOICING_LAG_MAX: int = int(round(SAMPLE_RATE / VOICING_F0_LO_HZ))  # 200 samples

_FORBIDDEN = ("feel_line", "gloss", "lyrics", "transcript", "route", "label")


class VirtualAuditoryBankNotImplemented(NotImplementedError):
    """Kept for import compatibility; no longer raised."""


def _clamp01(x: float) -> float:
    x = float(x)
    if x != x:
        return 0.0
    return max(0.0, min(1.0, x))


def _db(power: float) -> float:
    return 10.0 * math.log10(max(power, 1e-20))


def _db_to_unit(db: float) -> float:
    return _clamp01((db + DB_RANGE) / DB_RANGE)


def band_edges(n_bands: int = N_BANDS) -> np.ndarray:
    return F_LO * (F_HI / F_LO) ** (np.arange(n_bands + 1) / n_bands)


def check_provenance(provenance: Any, source_path: Any) -> None:
    """Validate an explicit provenance stamp and its matching source_path."""
    rule = PROVENANCE_SOURCE_RULES.get(provenance) if isinstance(provenance, str) else None
    if rule is None:
        raise ValueError(
            f"provenance must be one of {sorted(PROVENANCE_SOURCE_RULES)}, got {provenance!r}"
        )
    if not rule(source_path):
        raise ValueError(
            f"source_path {source_path!r} does not match provenance {provenance!r}"
        )


def build_bank(
    *,
    n_bands: int = N_BANDS,
    provenance: str = PROVENANCE_VIRTUAL,
    source_path: str = SOURCE_PATH_VIRTUAL,
    tau_linger: float = TAU_LINGER_DEFAULT,
) -> Dict[str, Any]:
    """Create an empty virtual bank; the dict is itself a valid (silent) pattern."""
    if n_bands < 1:
        raise ValueError(f"n_bands must be >= 1, got {n_bands}")
    if not tau_linger > 0:
        raise ValueError(f"tau_linger must be > 0, got {tau_linger}")
    check_provenance(provenance, source_path)
    return {
        "modality": "audio",
        "kind": KIND_AUDITORY_BANK,
        "bands": [0.0] * n_bands,
        "salience": [0.0] * n_bands,
        "envelope": 0.0,
        "hold": HOLD_EMPTY,
        "contour": {
            "syllabic_mod_3_6hz": 0.0,
            "roughness_10_40hz": 0.0,
            "voicing_periodicity": 0.0,
        },
        "provenance": provenance,
        "source_path": source_path,
        "_state": {
            "n": int(n_bands),
            "tau_linger": float(tau_linger),
            "follower": 0.0,
            "noise_floor_db": np.full(n_bands, -DB_RANGE),
            "since_offset_s": math.inf,
            "samples": np.zeros(ROUGH_WIN),
            "env_hist": np.zeros(int(SYLL_WIN_S * ENV_RATE)),
            "tick": 0,
        },
    }


def _follow(frame: np.ndarray, y: float) -> Tuple[float, np.ndarray, float]:
    """|x| follower, 10 ms attack / 150 ms release. Returns (state, 200 Hz subsamples, peak)."""
    a_att = 1.0 - math.exp(-1.0 / (ATTACK_S * SAMPLE_RATE))
    a_rel = 1.0 - math.exp(-1.0 / (RELEASE_S * SAMPLE_RATE))
    step = SAMPLE_RATE // ENV_RATE
    sub = np.empty(len(frame) // step)
    peak = y
    for i, v in enumerate(np.abs(frame).tolist()):
        y += (a_att if v > y else a_rel) * (v - y)
        if y > peak:
            peak = y
        if (i + 1) % step == 0:
            sub[(i + 1) // step - 1] = y
    return y, sub, peak


def _mod_depth(env: np.ndarray, rate: float, lo: float, hi: float) -> float:
    dc = float(env.mean())
    if dc <= 1e-9:
        return 0.0
    win = np.hanning(len(env))
    m = np.abs(np.fft.rfft((env - dc) * win)) / (win.sum() / 2.0)
    f = np.fft.rfftfreq(len(env), 1.0 / rate)
    sel = (f >= lo) & (f <= hi)
    return float(np.sqrt(np.sum(m[sel] ** 2))) / dc


def _roughness(samples: np.ndarray, edges: np.ndarray, band_power: np.ndarray) -> float:
    """Energy-weighted in-band envelope modulation depth in 10-40 Hz (beating)."""
    n = len(samples)
    spec = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(n, 1.0 / SAMPLE_RATE)
    total_w, acc = 0.0, 0.0
    for b in range(len(edges) - 1):
        idx = np.nonzero((freqs >= edges[b]) & (freqs < edges[b + 1]))[0]
        if not len(idx):
            continue
        an = np.zeros(n, dtype=complex)  # analytic signal of this band
        an[idx] = 2.0 * spec[idx]
        env = np.abs(np.fft.ifft(an))
        w = float(band_power[b])
        acc += w * _mod_depth(env, SAMPLE_RATE, 10.0, 40.0)
        total_w += w
    return _clamp01(acc / total_w) if total_w > 1e-20 else 0.0


def voicing_periodicity(frame: Any) -> float:
    """H-p pre-lexical voicing cue: normalized autocorrelation peak in [0.0, 1.0].

    Mean-removed hop; for each lag k in [VOICING_LAG_MIN, VOICING_LAG_MAX]
    (80-400 Hz at 16 kHz) compute r(k) = sum x[n]x[n+k] /
    sqrt(sum x[n]^2 * sum x[n+k]^2) over the overlap; return the largest r(k),
    clamped to [0, 1]. Periodic voiced sound -> near 1; broadband noise -> low.
    Silence, DC, or a degenerate overlap -> 0.0 (never NaN/Inf).
    Pure DSP: no words, speaker labels, or thresholds.
    """
    x = np.asarray(frame, dtype=np.float64)
    if x.ndim != 1 or len(x) <= VOICING_LAG_MAX or not np.all(np.isfinite(x)):
        return 0.0
    x = x - float(np.mean(x))
    if float(np.dot(x, x)) <= 1e-20:
        return 0.0
    best = 0.0
    for k in range(VOICING_LAG_MIN, VOICING_LAG_MAX + 1):
        a = x[:-k]
        b = x[k:]
        denom = math.sqrt(float(np.dot(a, a)) * float(np.dot(b, b)))
        if denom <= 1e-20:
            continue
        r = float(np.dot(a, b)) / denom
        if r > best:
            best = r
    return _clamp01(best)


def tick_bank(
    bank: Dict[str, Any],
    frame: Any,
    *,
    provenance: str = PROVENANCE_VIRTUAL,
) -> Dict[str, Any]:
    """Hear one 50 ms mono PCM frame; update bank in place; return the pattern.

    The caller's provenance must equal the provenance the bank was built with.
    """
    check_provenance(provenance, bank.get("source_path"))
    check_provenance(bank.get("provenance"), bank.get("source_path"))
    if provenance != bank.get("provenance"):
        raise ValueError(
            f"provenance {provenance!r} does not match bank provenance {bank.get('provenance')!r}"
        )
    st = bank.get("_state")
    if not isinstance(st, dict):
        raise ValueError("bank was not built by build_bank")
    x = np.asarray(frame, dtype=np.float64)
    if x.ndim != 1 or len(x) != HOP:
        raise ValueError(f"frame must be mono with {HOP} samples (16 kHz, 50 ms), got {x.shape}")
    if not np.all(np.isfinite(x)):
        raise ValueError("frame contains non-finite samples")
    n = st["n"]
    dt = HOP / SAMPLE_RATE
    edges = band_edges(n)

    # Bands: Hann-windowed power per band vs fixed full-scale reference (sine 1.0 -> ~-3 dB).
    win = np.hanning(HOP)
    spec = np.abs(np.fft.rfft(x * win)) ** 2 / (np.sum(win**2) * HOP / 2.0)
    freqs = np.fft.rfftfreq(HOP, 1.0 / SAMPLE_RATE)
    band_power = np.array(
        [spec[(freqs >= edges[b]) & (freqs < edges[b + 1])].sum() for b in range(n)]
    )
    band_db = np.array([_db(p) for p in band_power])
    bands = [_db_to_unit(d) for d in band_db]

    # Salience over a per-band noise floor (fast down, slow up).
    nf = st["noise_floor_db"]
    alpha = 1.0 - math.exp(-dt / NOISE_FLOOR_RISE_S)
    nf = np.maximum(np.where(band_db < nf, band_db, nf + alpha * (band_db - nf)), -DB_RANGE)
    st["noise_floor_db"] = nf
    salience = [_clamp01((band_db[b] - nf[b]) / SALIENCE_RANGE_DB) for b in range(n)]

    # Envelope follower (frame peak of the follower, in fixed-reference dB).
    y, sub, peak = _follow(x, st["follower"])
    st["follower"] = y
    envelope = _db_to_unit(20.0 * math.log10(max(peak, 1e-10)))
    st["env_hist"] = np.concatenate([st["env_hist"][len(sub):], sub])
    st["samples"] = np.concatenate([st["samples"][HOP:], x])

    # Hold: offset = last frame whose own level was above the floor.
    if _db(float(np.mean(x * x))) >= FLOOR_DB:
        st["since_offset_s"] = 0.0
        hold = HOLD_PRESENT if envelope >= THETA_ON else HOLD_PRESENT_AND_QUIET
    else:
        st["since_offset_s"] += dt
        in_window = st["since_offset_s"] < 3.0 * st["tau_linger"] - 1e-9
        hold = HOLD_LINGER if in_window else HOLD_EMPTY

    contour = {
        "syllabic_mod_3_6hz": _clamp01(_mod_depth(st["env_hist"], ENV_RATE, 3.0, 6.0)),
        "roughness_10_40hz": _roughness(st["samples"], edges, band_power),
        "voicing_periodicity": voicing_periodicity(x),
    }
    st["tick"] += 1
    pattern: Dict[str, Any] = {
        "modality": "audio",
        "kind": KIND_AUDITORY_BANK,
        "bands": bands,
        "salience": salience,
        "envelope": envelope,
        "hold": hold,
        "contour": contour,
        "provenance": bank["provenance"],
        "source_path": bank["source_path"],
    }
    bank.update(pattern)
    return pattern


def band_stimuli_from_pattern(pattern: Mapping[str, Any]) -> List[Stimulus]:
    """Expand a pattern into N Modality.AUDIO Stimuli (data.kind=auditory_band)."""
    assert_activation_pattern_contract(pattern, n=len(pattern.get("bands") or []) or N_BANDS)
    bands = list(pattern["bands"])
    sal = list(pattern.get("salience") or [0.0] * len(bands))
    out: List[Stimulus] = []
    for i, value in enumerate(bands):
        out.append(
            Stimulus(
                modality=Modality.AUDIO,
                data={
                    "kind": KIND_AUDITORY_BAND,
                    "band_index": i,
                    "value": _clamp01(value),
                    "envelope": _clamp01(pattern.get("envelope") or 0.0),
                    "hold": str(pattern.get("hold") or HOLD_EMPTY),
                    "provenance": str(pattern["provenance"]),
                    "source_path": str(pattern["source_path"]),
                },
                confidence=_clamp01(sal[i]),  # salience over noise floor, not value
                source=STIMULUS_SOURCE_BY_PROVENANCE[str(pattern["provenance"])],
            )
        )
    return out


def assert_activation_pattern_contract(pattern: Mapping[str, Any], *, n: int = N_BANDS) -> None:
    """Pure contract checker (no feel_line prose, no route label)."""
    if not isinstance(pattern, Mapping):
        raise AssertionError(f"activation pattern must be a mapping, got {type(pattern)!r}")
    bands = pattern.get("bands")
    if not isinstance(bands, Sequence) or isinstance(bands, (str, bytes)):
        raise AssertionError("pattern.bands must be a sequence of floats")
    if len(bands) != n:
        raise AssertionError(f"pattern.bands length must be {n}, got {len(bands)}")
    for i, v in enumerate(bands):
        if not (0.0 <= float(v) <= 1.0):
            raise AssertionError(f"bands[{i}]={float(v)} out of [0,1]")
    env_f = float(pattern.get("envelope"))
    if not (0.0 <= env_f <= 1.0):
        raise AssertionError(f"envelope={env_f} out of [0,1]")
    if pattern.get("hold") not in HOLD_VALUES:
        raise AssertionError(f"hold must be one of {sorted(HOLD_VALUES)}, got {pattern.get('hold')!r}")
    try:
        check_provenance(pattern.get("provenance"), pattern.get("source_path"))
    except ValueError as e:
        raise AssertionError(str(e)) from e
    for k in _FORBIDDEN:
        if k in pattern:
            raise AssertionError(f"pattern must not carry {k!r}")


def mean_energy(pattern: Mapping[str, Any]) -> float:
    bands = pattern.get("bands") or []
    return float(sum(float(x) for x in bands) / len(bands)) if bands else 0.0


def envelope_series_variance(series: Sequence[float]) -> float:
    vals = [float(x) for x in series]
    if len(vals) < 2:
        return 0.0
    m = sum(vals) / len(vals)
    return sum((x - m) ** 2 for x in vals) / len(vals)
