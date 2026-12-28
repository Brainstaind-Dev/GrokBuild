"""H-l pinned thresholds (Bob's pen, 2026-12-28).

FLOOR_DB = -65.0 dBFS frame RMS and THETA_ON = 0.28 (peak envelope, fixed
reference: 0 dBFS -> 1.0, -80 dBFS -> 0.0, so 0.28 = -57.6 dBFS), pinned from
the witnessed stereo ICS-43434 quiet-room sitting (mono P50 -71.92, P99 -66.48
dBFS) and normal-voice capture (speech envelope P50 0.300, max 0.407).

Behavioral checks drive the real tick_bank with 16 kHz mono hops scaled to a
known frame RMS. No hardware.
"""
from __future__ import annotations

import numpy as np
import pytest

import reflexkernel.perception.auditory_bank_core as core

SR = 16000
HOP = 800


def _at_rms_db(x: np.ndarray, db: float) -> np.ndarray:
    r = float(np.sqrt(np.mean(x * x)))
    return x * (10.0 ** (db / 20.0) / r)


def _sine(i: int, f: float = 440.0) -> np.ndarray:
    t = (np.arange(HOP) + i * HOP) / SR
    return np.sin(2 * np.pi * f * t)


def _holds_at(db: float, gen, n: int = 40, skip: int = 5):
    bank = core.build_bank()
    pats = []
    for i in range(n):
        x = _at_rms_db(gen(i), db)
        assert core._db(float(np.mean(x * x))) == pytest.approx(db, abs=1e-6)
        pats.append(core.tick_bank(bank, x))
    return pats, [p["hold"] for p in pats[skip:]]


def test_hl_constants_are_pinned():
    assert core.FLOOR_DB == -65.0
    assert core.THETA_ON == 0.28
    # THETA_ON is on the fixed-reference envelope scale: 0.28 == -57.6 dBFS.
    assert core.THETA_ON * core.DB_RANGE - core.DB_RANGE == pytest.approx(-57.6, abs=1e-9)


@pytest.mark.parametrize("kind", ["sine", "noise"])
def test_quiet_room_level_stays_empty(kind):
    rng = np.random.default_rng(7)
    gen = _sine if kind == "sine" else (lambda i: rng.normal(0, 1, HOP))
    _, holds = _holds_at(-71.9, gen, skip=0)
    assert set(holds) == {core.HOLD_EMPTY}, holds


@pytest.mark.parametrize("kind", ["sine", "noise"])
def test_soft_sound_above_floor_is_present_and_quiet(kind):
    rng = np.random.default_rng(7)
    gen = _sine if kind == "sine" else (lambda i: rng.normal(0, 1, HOP))
    pats, holds = _holds_at(-62.0, gen)
    assert set(holds) == {core.HOLD_PRESENT_AND_QUIET}, holds
    assert all(p["envelope"] < core.THETA_ON for p in pats[5:])


@pytest.mark.parametrize("kind", ["sine", "noise"])
def test_normal_speech_level_is_present(kind):
    rng = np.random.default_rng(7)
    gen = _sine if kind == "sine" else (lambda i: rng.normal(0, 1, HOP))
    pats, holds = _holds_at(-55.0, gen)
    assert set(holds) == {core.HOLD_PRESENT}, holds
    assert all(p["envelope"] >= core.THETA_ON for p in pats[5:])


def test_floor_boundary_is_inclusive_at_minus_65():
    _, below = _holds_at(-65.1, _sine, skip=0)
    _, at = _holds_at(-65.0, _sine, skip=0)
    assert set(below) == {core.HOLD_EMPTY}
    assert set(at) == {core.HOLD_PRESENT_AND_QUIET}
