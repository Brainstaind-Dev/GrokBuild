"""H-k: Stimulus.source follows the pattern provenance (hardware audio is never labeled virtual)."""

from __future__ import annotations

import numpy as np
import pytest

import reflexkernel.perception.auditory_bank_core as core
import reflexkernel.perception.ics43434_adapter as ics
import reflexkernel.perception.virtual_auditory_bank as vab

HOP = 800
SR = 16000


def _tone(freq=800.0, amp=0.3, n=HOP * 20):
    t = np.arange(n) / SR
    return amp * np.sin(2 * np.pi * freq * t)


def _virtual_pattern():
    bank = vab.build_bank()
    x = _tone()
    p = None
    for i in range(0, len(x), HOP):
        p = vab.tick_bank(bank, x[i : i + HOP])
    return p


def _hardware_patterns(channel="left"):
    x = _tone()
    rng = np.random.default_rng(3)
    other = rng.integers(-4, 5, len(x)).astype(np.float64) / float(2 ** 23)
    left, right = (x, other) if channel == "left" else (other, x)
    frames = np.stack([ics.pack_s32_24in32(left), ics.pack_s32_24in32(right)], axis=1)
    bus = ics.FakeI2SPCMBus(frames)
    ad = ics.ICS43434CaptureAdapter(bus, channel=channel, bus_sample_rate=SR)
    assert ad.connect() is True
    out = []
    for _ in range(100):
        s = ad.step()
        if not s.ok:
            break
        out.append(s.pattern)
    assert out
    return out


def test_source_constants():
    assert core.STIMULUS_SOURCE_VIRTUAL == "virtual_auditory_bank"
    assert core.STIMULUS_SOURCE_HARDWARE == "hardware_auditory_bank"
    assert core.STIMULUS_SOURCE_BY_PROVENANCE == {
        "virtual": "virtual_auditory_bank",
        "hardware": "hardware_auditory_bank",
    }


def test_virtual_core_stimuli_keep_virtual_source():
    p = _virtual_pattern()
    assert p["provenance"] == "virtual"
    stims = core.band_stimuli_from_pattern(p)
    assert len(stims) == core.N_BANDS
    for s in stims:
        assert s.source == "virtual_auditory_bank"
        assert s.data["provenance"] == "virtual"


def test_virtual_bank_wrapper_stimuli_keep_virtual_source():
    stims = vab.band_stimuli_from_pattern(_virtual_pattern())
    assert stims and all(s.source == "virtual_auditory_bank" for s in stims)


@pytest.mark.parametrize("channel", ["left", "right"])
def test_hardware_adapter_stimuli_get_hardware_source(channel):
    for p in _hardware_patterns(channel):
        assert p["provenance"] == "hardware"
        assert p["source_path"] == "hw:ics43434_" + channel
        stims = core.band_stimuli_from_pattern(p)
        assert len(stims) == core.N_BANDS
        for s in stims:
            assert s.source != "virtual_auditory_bank"
            assert s.source == "hardware_auditory_bank"
            assert s.data["provenance"] == "hardware"
            assert s.data["source_path"] == "hw:ics43434_" + channel


def test_hardware_pattern_rejected_by_virtual_wrapper():
    p = _hardware_patterns()[-1]
    with pytest.raises(AssertionError):
        vab.band_stimuli_from_pattern(p)


def test_virtual_auditory_bank_stays_virtual_only():
    with pytest.raises(ValueError):
        vab.build_bank(provenance="hardware", source_path="hw:ics43434_left")
    bank = vab.build_bank()
    assert bank["provenance"] == "virtual"
