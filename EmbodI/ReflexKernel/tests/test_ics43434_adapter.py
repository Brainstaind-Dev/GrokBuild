"""ICS-43434 I2S PCM capture adapter — offline synthetic PCM tests.

All audio is generated in-test as stereo S32_LE (24-bit signed, left-justified
in 32-bit slots) at 16 kHz or 48 kHz and served by FakeI2SPCMBus. No hardware,
no sounddevice, no AfferentBus. No threshold numbers are introduced: level
comparisons reuse the bank's own fixed-reference constants.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

import reflexkernel.perception.auditory_bank_core as core
import reflexkernel.perception.ics43434_adapter as ics
import reflexkernel.perception.virtual_auditory_bank as vab
from reflexkernel.types import ResidualReason

HOP = 800
FULL = float(2 ** 23)


# ---------------------------------------------------------------- synthesis


def tone(freq: float, seconds: float, sr: int, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(round(seconds * sr))) / sr
    return amp * np.sin(2 * np.pi * freq * t)


def pulsed(freq: float, seconds: float, sr: int, pulse_hz: float = 2.0, amp: float = 0.5):
    t = np.arange(int(round(seconds * sr))) / sr
    gate = (np.sin(2 * np.pi * pulse_hz * t) > 0).astype(float)
    return amp * np.sin(2 * np.pi * freq * t) * gate


def dither(n: int, seed: int = 3, lsb: int = 4) -> np.ndarray:
    """Quiet non-zero LSB dither (never exactly zero): a live mic at rest."""
    rng = np.random.default_rng(seed)
    vals = rng.integers(-lsb, lsb + 1, n)
    vals[vals == 0] = 1
    return np.left_shift(vals.astype(np.int32), 8)


def stereo(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    n = min(len(left), len(right))
    return np.stack([np.asarray(left[:n], dtype=np.int32), np.asarray(right[:n], dtype=np.int32)], 1)


def stereo_float(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    return stereo(ics.pack_s32_24in32(left), ics.pack_s32_24in32(right))


def run_adapter(frames: np.ndarray, *, channel="left", rate=48000, steps=None):
    bus = ics.FakeI2SPCMBus(frames)
    ad = ics.ICS43434CaptureAdapter(bus, channel=channel, bus_sample_rate=rate)
    assert ad.connect() is True
    out = []
    limit = steps if steps is not None else 10_000
    for _ in range(limit):
        s = ad.step()
        if not s.ok:
            break
        out.append(s)
    return ad, bus, out


def tick_of(ad) -> int:
    return int(ad.bank["_state"]["tick"])


# ---------------------------------------------------------------- framing math


def test_unpack_24in32_sign_and_full_scale_no_normalization():
    raw = np.array([0, 1 << 8, -(1 << 8), (2 ** 23 - 1) << 8, -(2 ** 23) << 8, 0xFF], dtype=np.int32)
    x = ics.unpack_s32_24in32(raw)
    assert x.dtype == np.float64
    assert x[0] == 0.0
    assert x[1] == pytest.approx(1.0 / FULL)
    assert x[2] == pytest.approx(-1.0 / FULL)
    assert x[3] == pytest.approx((FULL - 1) / FULL)  # + full scale stays just under 1.0
    assert x[4] == -1.0
    assert x[5] == 0.0  # low 8 slot bits are not sample bits
    # Half scale stays half scale: nothing rescales a clip to its own peak.
    half = ics.unpack_s32_24in32(ics.pack_s32_24in32(np.array([0.5, -0.25])))
    assert half[0] == pytest.approx(0.5, abs=1e-6)
    assert half[1] == pytest.approx(-0.25, abs=1e-6)
    with pytest.raises(ValueError):
        ics.unpack_s32_24in32(np.zeros(4, dtype=np.float32))


def test_decimator_is_symmetric_unity_dc_and_rejects_above_8khz():
    h = ics.design_decimator()
    assert len(h) % 2 == 1
    assert np.allclose(h, h[::-1])
    assert h.sum() == pytest.approx(1.0)
    f = np.fft.rfftfreq(8192, 1.0 / 48000)
    H = np.abs(np.fft.rfft(h, 8192))
    assert H[f <= 6000].min() > 0.98  # passband preserved
    assert H[f >= 16000].max() < 0.01  # would alias into the 16 kHz band


@pytest.mark.parametrize("bad", ["mid", "LEFT", "", None, 0])
def test_invalid_channel_rejected(bad):
    with pytest.raises(ValueError):
        ics.ICS43434CaptureAdapter(ics.FakeI2SPCMBus(), channel=bad)


@pytest.mark.parametrize("bad", [44100, 8000, 32000, 0, True])
def test_unsupported_bus_rate_rejected(bad):
    with pytest.raises(ValueError):
        ics.ICS43434CaptureAdapter(ics.FakeI2SPCMBus(), bus_sample_rate=bad)


# ---------------------------------------------------------------- hearing


@pytest.mark.parametrize("rate", [16000, 48000])
def test_pure_tone_lands_in_its_band(rate):
    x = tone(1000.0, 1.5, rate, amp=0.3)
    q = dither(len(x))
    frames = stereo(ics.pack_s32_24in32(x) + q, q)
    ad, bus, out = run_adapter(frames, rate=rate)
    assert len(out) >= 20
    p = out[-1].pattern
    core.assert_activation_pattern_contract(p)
    edges = core.band_edges()
    k = int(np.argmax(p["bands"]))
    assert edges[k] <= 1000.0 < edges[k + 1]
    assert p["hold"] == core.HOLD_PRESENT
    assert bus.read_sizes and set(bus.read_sizes) == {HOP * rate // 16000}


def test_48k_matches_16k_direct_for_same_tone():
    x16 = tone(1000.0, 1.5, 16000, amp=0.3)
    x48 = tone(1000.0, 1.5, 48000, amp=0.3)
    q16, q48 = dither(len(x16)), dither(len(x48))
    _, _, o16 = run_adapter(stereo(ics.pack_s32_24in32(x16) + q16, q16), rate=16000)
    _, _, o48 = run_adapter(stereo(ics.pack_s32_24in32(x48) + q48, q48), rate=48000)
    n = min(len(o16), len(o48))
    e16 = np.array([s.pattern["envelope"] for s in o16[-n + 5:]])
    e48 = np.array([s.pattern["envelope"] for s in o48[-n + 5:]])
    m = min(len(e16), len(e48))
    assert np.max(np.abs(e16[-m:] - e48[-m:])) < 0.02
    assert int(np.argmax(o16[-1].pattern["bands"])) == int(np.argmax(o48[-1].pattern["bands"]))


@pytest.mark.parametrize("rate", [16000, 48000])
def test_pulsed_tone_envelope_varies_more_than_steady(rate):
    q = dither(int(1.5 * rate))
    _, _, steady = run_adapter(stereo(ics.pack_s32_24in32(tone(1000, 1.5, rate)) + q, q), rate=rate)
    _, _, pulse = run_adapter(stereo(ics.pack_s32_24in32(pulsed(1000, 1.5, rate)) + q, q), rate=rate)
    vs = core.envelope_series_variance([s.pattern["envelope"] for s in steady[5:]])
    vp = core.envelope_series_variance([s.pattern["envelope"] for s in pulse[5:]])
    assert vp > 50 * max(vs, 1e-9)


@pytest.mark.parametrize("rate", [16000, 48000])
def test_quiet_dither_is_heard_as_quiet_not_faulted(rate):
    q = dither(int(1.0 * rate))
    ad, _, out = run_adapter(stereo(q, dither(len(q), seed=9)), rate=rate)
    assert len(out) >= 10
    assert all(s.ok for s in out)
    assert out[-1].pattern["hold"] in (core.HOLD_PRESENT_AND_QUIET, core.HOLD_LINGER, core.HOLD_EMPTY)
    assert out[-1].pattern["envelope"] < core.THETA_ON


def test_full_scale_and_half_scale_keep_fixed_reference():
    rate = 48000
    full = ics.pack_s32_24in32(tone(1000, 1.0, rate, amp=1.0))
    half = ics.pack_s32_24in32(tone(1000, 1.0, rate, amp=0.5))
    z = dither(len(full))
    _, _, of = run_adapter(stereo(full, z), rate=rate)
    _, _, oh = run_adapter(stereo(half, z), rate=rate)
    ef, eh = of[-1].pattern["envelope"], oh[-1].pattern["envelope"]
    # -6 dB on the fixed 80 dB scale is 6/80 = 0.075; per-clip normalization would erase it.
    assert ef - eh == pytest.approx(6.0 / core.DB_RANGE, abs=0.015)
    kf = int(np.argmax(of[-1].pattern["bands"]))
    assert of[-1].pattern["bands"][kf] - oh[-1].pattern["bands"][kf] > 0.04


def test_clipped_full_scale_square_is_not_rescaled_below_full_scale():
    rate = 16000
    t = np.arange(rate) / rate
    sq = np.sign(np.sin(2 * np.pi * 500 * t))  # clips at +/-1
    z = dither(len(sq))
    _, _, o = run_adapter(stereo(ics.pack_s32_24in32(sq), z), rate=rate)
    sine = ics.pack_s32_24in32(tone(500, 1.0, rate, amp=1.0))
    _, _, os_ = run_adapter(stereo(sine, z), rate=rate)
    assert o[-1].ok and os_[-1].ok
    assert o[-1].pattern["envelope"] >= os_[-1].pattern["envelope"] - 1e-9


@pytest.mark.parametrize("rate", [16000, 48000])
def test_left_right_ear_isolation(rate):
    x = ics.pack_s32_24in32(tone(1000, 1.0, rate, amp=0.4))
    q = dither(len(x))
    frames = stereo(x + q, q)  # sound only on the left slot
    _, _, left = run_adapter(frames, channel="left", rate=rate)
    _, _, right = run_adapter(frames, channel="right", rate=rate)
    assert max(left[-1].pattern["bands"]) > 0.5
    assert max(right[-1].pattern["bands"]) < 0.1
    assert left[-1].source_path == "hw:ics43434_left"
    assert right[-1].source_path == "hw:ics43434_right"
    frames_r = stereo(q, x + q)
    _, _, right2 = run_adapter(frames_r, channel="right", rate=rate)
    _, _, left2 = run_adapter(frames_r, channel="left", rate=rate)
    assert max(right2[-1].pattern["bands"]) > 0.5
    assert max(left2[-1].pattern["bands"]) < 0.1


# ---------------------------------------------------------------- provenance


def test_adapter_stamps_hardware_provenance():
    rate = 16000
    q = dither(rate)
    for ch in ("left", "right"):
        ad, _, out = run_adapter(stereo(ics.pack_s32_24in32(tone(800, 1.0, rate)) + q, q), channel=ch)
        assert out
        for s in out:
            assert s.provenance == "hardware"
            assert s.source_path == f"hw:ics43434_{ch}"
            assert s.pattern["provenance"] == "hardware"
            assert s.pattern["source_path"] == f"hw:ics43434_{ch}"
        assert ad.bank["provenance"] == "hardware"


def test_virtual_bank_still_rejects_hardware():
    with pytest.raises(ValueError):
        vab.build_bank(provenance="hardware")
    with pytest.raises(ValueError):
        vab.build_bank(source_path="hw:ics43434_left")
    bank = vab.build_bank()
    with pytest.raises(ValueError):
        vab.tick_bank(bank, np.zeros(HOP), provenance="hardware")
    hw = core.build_bank(provenance="hardware", source_path="hw:ics43434_left")
    with pytest.raises(ValueError):
        vab.tick_bank(hw, np.zeros(HOP))
    with pytest.raises(AssertionError):
        vab.assert_activation_pattern_contract(core.tick_bank(hw, np.zeros(HOP), provenance="hardware"))
    assert vab.build_bank()["provenance"] == "virtual"


def test_core_rejects_mismatched_or_unknown_provenance():
    with pytest.raises(ValueError):
        core.build_bank(provenance="hardware", source_path="virtual")
    with pytest.raises(ValueError):
        core.build_bank(provenance="hardware", source_path="hw:")
    with pytest.raises(ValueError):
        core.build_bank(provenance="sim", source_path="sim")
    hw = core.build_bank(provenance="hardware", source_path="hw:ics43434_right")
    with pytest.raises(ValueError):
        core.tick_bank(hw, np.zeros(HOP), provenance="virtual")


def test_core_matches_virtual_bank_exactly_on_virtual_input():
    x = tone(440, 1.0, 16000)
    a, b = vab.build_bank(), core.build_bank()
    for i in range(len(x) // HOP):
        fr = x[i * HOP:(i + 1) * HOP]
        pa, pb = vab.tick_bank(a, fr), core.tick_bank(b, fr)
        assert pa == pb


def test_neither_module_touches_afferent_bus():
    here = Path(ics.__file__).parent
    for name in ("ics43434_adapter.py", "auditory_bank_core.py", "virtual_auditory_bank.py"):
        src = (here / name).read_text()
        assert "afferent" not in re.sub(r"(off|rides) afferentbus", "", src.lower()), name
    code = (
        "import sys, reflexkernel.perception.ics43434_adapter, "
        "reflexkernel.perception.auditory_bank_core; "
        "bad=[m for m in sys.modules if 'afferent' in m or m == 'sounddevice']; print(bad)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "[]"


def test_sounddevice_backend_missing_library_raises_clean_connect_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    bus = ics.SounddeviceI2SPCMBus()
    with pytest.raises(ics.ICS43434ConnectError):
        bus.open()
    ad = ics.ICS43434CaptureAdapter(bus_sample_rate=16000)
    assert ad.connect() is False
    assert ad.connected is False
    assert ad.step().reason is ResidualReason.NOT_CONNECTED


# ---------------------------------------------------------------- faults


def _live_frames(rate=16000, seconds=1.0):
    q = dither(int(seconds * rate))
    return stereo(ics.pack_s32_24in32(tone(1000, seconds, rate)) + q, q)


def test_not_connected_before_connect_and_bank_untouched():
    ad = ics.ICS43434CaptureAdapter(_live_bus(), bus_sample_rate=16000)
    s = ad.step()
    assert s.ok is False and s.reason is ResidualReason.NOT_CONNECTED and s.pattern is None
    assert tick_of(ad) == 0


def _live_bus(rate=16000):
    return ics.FakeI2SPCMBus(_live_frames(rate))


@pytest.mark.parametrize("script,fail_open", [([OSError("no ack")], False), (["overrun"], False),
                                             (["short"], False), ([], True)])
def test_connect_false_when_first_read_faults_or_open_fails(script, fail_open):
    bus = ics.FakeI2SPCMBus(_live_frames(), script=script, fail_open=fail_open)
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect() is False
    assert ad.connected is False
    assert ad.step().reason is ResidualReason.NOT_CONNECTED
    assert tick_of(ad) == 0


def test_connect_false_on_stuck_zero_first_block():
    bus = ics.FakeI2SPCMBus(np.zeros((HOP * 4, 2), dtype=np.int32))
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect() is False
    assert ad.connected is False


def test_read_exception_reconnects_once_and_recovers():
    bus = _live_bus()
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect()
    before = tick_of(ad)
    bus.push_script(OSError("i2s glitch"))
    s = ad.step()
    assert s.ok is True  # one reconnect, retry read succeeded
    assert ad.reconnect_attempts == 1
    assert bus.open_calls == 2
    assert tick_of(ad) == before + 1
    assert ad.connected is True


def test_read_exception_and_failed_reconnect_is_read_error_without_bank_advance():
    bus = ics.FakeI2SPCMBus(_live_frames(), reopen_failures=1)
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect()
    before = tick_of(ad)
    hold_before = ad.bank["hold"]
    bus.push_script(OSError("i2s down"))
    s = ad.step()
    assert s.ok is False and s.reason is ResidualReason.READ_ERROR and s.pattern is None
    assert ad.reconnect_attempts == 1  # exactly one attempt, no scan
    assert bus.open_calls == 2
    assert tick_of(ad) == before
    assert ad.bank["hold"] == hold_before
    assert ad.connected is False
    assert ad.step().reason is ResidualReason.NOT_CONNECTED


def test_retry_after_reconnect_failing_again_is_read_error():
    bus = _live_bus()
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect()
    before = tick_of(ad)
    bus.push_script(OSError("x"), OSError("y"))
    s = ad.step()
    assert s.reason is ResidualReason.READ_ERROR
    assert ad.reconnect_attempts == 1
    assert tick_of(ad) == before


def test_overrun_reconnects_once_and_recovers_or_faults():
    bus = _live_bus()
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect()
    bus.push_script("overrun")
    assert ad.step().ok is True
    assert ad.reconnect_attempts == 1
    before = tick_of(ad)
    bus.push_script("overrun", "overrun")
    s = ad.step()
    assert s.ok is False and s.reason is ResidualReason.READ_ERROR
    assert ad.reconnect_attempts == 2
    assert tick_of(ad) == before


@pytest.mark.parametrize("fault", ["short", "shape"])
def test_short_read_or_wrong_shape_is_invalid_reading(fault):
    bus = _live_bus()
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect()
    before = tick_of(ad)
    bus.push_script(fault)
    s = ad.step()
    assert s.ok is False and s.reason is ResidualReason.INVALID_READING and s.pattern is None
    assert ad.reconnect_attempts == 0  # invalid data is not a link error
    assert tick_of(ad) == before


def test_stuck_all_zero_block_is_invalid_not_silence_and_never_feeds_zeros():
    rate = 16000
    loud = _live_frames(rate, 1.0)
    bus = ics.FakeI2SPCMBus(loud)
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=rate)
    assert ad.connect()
    for _ in range(5):
        assert ad.step().ok
    assert ad.bank["hold"] == core.HOLD_PRESENT
    before = tick_of(ad)
    samples_before = ad.bank["_state"]["samples"].copy()
    since_before = ad.bank["_state"]["since_offset_s"]
    bus._frames = np.zeros((HOP * 6, 2), dtype=np.int32)  # dead bus from here on
    bus._pos = 0
    faults = [ad.step() for _ in range(6)]
    assert all((not s.ok) and s.reason is ResidualReason.INVALID_READING for s in faults)
    assert tick_of(ad) == before
    assert np.array_equal(ad.bank["_state"]["samples"], samples_before)
    assert ad.bank["_state"]["since_offset_s"] == since_before
    assert ad.bank["hold"] == core.HOLD_PRESENT  # did not drift toward linger/empty


def test_other_channel_stuck_zero_does_not_fault_selected_channel():
    rate = 16000
    x = ics.pack_s32_24in32(tone(1000, 0.5, rate)) + dither(rate // 2)
    frames = stereo(x, np.zeros(len(x), dtype=np.int32))
    _, _, out = run_adapter(frames, channel="left", rate=rate)
    assert len(out) >= 5


def test_faulted_hops_do_not_advance_bank_for_any_fault():
    bus = _live_bus()
    ad = ics.ICS43434CaptureAdapter(bus, bus_sample_rate=16000)
    assert ad.connect()
    assert ad.step().ok
    for script, reason in [(["short"], ResidualReason.INVALID_READING),
                           (["shape"], ResidualReason.INVALID_READING)]:
        before = tick_of(ad)
        bus.push_script(*script)
        s = ad.step()
        assert s.reason is reason and s.pattern is None
        assert tick_of(ad) == before


def test_step_result_invariants():
    with pytest.raises(ValueError):
        ics.AuditoryCaptureStep(True, None, None, None, "hardware", "hw:ics43434_left")
    with pytest.raises(ValueError):
        ics.AuditoryCaptureStep(False, None, None, "x", "hardware", "hw:ics43434_left")


def test_fake_bus_satisfies_protocol():
    assert isinstance(ics.FakeI2SPCMBus(), ics.I2SPCMBus)
