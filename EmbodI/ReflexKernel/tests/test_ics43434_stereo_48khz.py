"""Pi 5 stereo ICS-43434 48 kHz S32_LE adapter (sndrpigooglevoi) - offline tests.

Synthetic stereo S32_LE at 48 kHz served by FakeI2SPCMBus. No hardware.
Covers: stereo decode, stateful DC-blocking high-pass, stateful anti-aliased
3:1 decimation, L/R isolation + HopTee / bank handoff, and AfferentBus loading
configs/auditory_stereo_ics43434_map.yaml. H-l constants are asserted at
their pinned values (Bob, 2026-12-28).
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

import reflexkernel.perception.auditory_bank_core as core
import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception.afferent_bus import AfferentBus, FakeDeviceEnumerator
from reflexkernel.perception.auditory_hop_tee import HopTee
from reflexkernel.types import ResidualReason, Stimulus

RK_ROOT = Path(__file__).resolve().parents[1]
STEREO_MAP = RK_ROOT / "configs" / "auditory_stereo_ics43434_map.yaml"
SR = 48000
HOP48 = 2400
HOP16 = 800
EARS = ["hw:ics43434_left", "hw:ics43434_right"]


def tone(freq, seconds, sr=SR, amp=0.3, phase=0.0):
    t = np.arange(int(round(seconds * sr))) / sr
    return amp * np.sin(2 * np.pi * freq * t + phase)


def dither(n, seed=3, lsb=4):
    rng = np.random.default_rng(seed)
    vals = rng.integers(-lsb, lsb + 1, n)
    vals[vals == 0] = 1
    return np.left_shift(vals.astype(np.int32), 8)


def frames_of(left_f, right_f, dc_l=0.0, dc_r=0.0):
    n = min(len(left_f), len(right_f))
    left = ics.pack_s32_24in32(np.asarray(left_f[:n]) + dc_l) + dither(n, 3)
    right = ics.pack_s32_24in32(np.asarray(right_f[:n]) + dc_r) + dither(n, 9)
    return np.stack([left, right], axis=1)


def rms_db(x):
    x = np.asarray(x, dtype=np.float64)
    return 20.0 * np.log10(max(float(np.sqrt(np.mean(x * x))), 1e-15))


def run_stereo(frames, steps=None, tee=None):
    bus = ics.FakeI2SPCMBus(frames)
    ad = ics.ICS43434Stereo48kAdapter(bus, hop_tee=tee)
    assert ad.connect() is True
    out = []
    # H-aj: consume the waking hush first; these tests exercise the audio after it.
    for _ in range(ics.WAKING_HUSH_HOPS):
        hushed = ad.step()
        assert not hushed.ok and hushed.marker == ics.EAR_OPENED
    for _ in range(steps if steps is not None else 10_000):
        s = ad.step()
        if not s.ok:
            break
        out.append((s, ad.last_stereo_hop))
    return ad, bus, out


# ---------------------------------------------------------------- 1. decode


def test_stereo_decode_channel_order_and_scale_equivalence():
    rng = np.random.default_rng(7)
    s24 = rng.integers(-(2 ** 23), 2 ** 23, size=(500, 2)).astype(np.int64)
    raw = np.left_shift(s24, 8).astype(np.int32)
    # Make the ears distinguishable: left positive-ish, right negative-ish.
    raw[:, 0] = np.abs(raw[:, 0])
    raw[:, 1] = -np.abs(raw[:, 1])
    x = ics.decode_s32le_stereo(raw)
    assert x.dtype == np.float64 and x.shape == (500, 2)
    direct = raw.astype(np.float64) / 2147483648.0
    shifted = np.right_shift(raw.astype(np.int64), 8).astype(np.float64) / 8388608.0
    assert np.array_equal(x, direct)
    assert np.array_equal(direct, shifted)  # exact equivalence on left-justified words
    assert np.all(x[:, 0] >= 0) and np.all(x[:, 1] <= 0)  # Ch 0 = Left, Ch 1 = Right
    assert x.min() >= -1.0 and x.max() < 1.0
    full = np.array([[-(2 ** 31), (2 ** 31 - 256)]], dtype=np.int32)
    xf = ics.decode_s32le_stereo(full)
    assert xf[0, 0] == -1.0 and xf[0, 1] == pytest.approx((2 ** 23 - 1) / 2 ** 23)
    with pytest.raises(ValueError):
        ics.decode_s32le_stereo(np.zeros(10, dtype=np.int32))
    with pytest.raises(ValueError):
        ics.decode_s32le_stereo(np.zeros((10, 2), dtype=np.float32))


def test_stereo_adapter_is_fixed_48k_and_reads_2400_frame_blocks():
    assert ics.STEREO_BUS_RATE == 48000 and ics.STEREO_HOP_FRAMES == HOP48
    assert ics.CHANNELS == {"left": 0, "right": 1}
    _, bus, out = run_stereo(frames_of(tone(1000, 0.8), tone(1000, 0.8)), steps=5)
    assert set(bus.read_sizes) == {HOP48}
    assert len(out) == 5


# ---------------------------------------------------------------- 2. DC block


def test_dc_block_removes_static_offset_and_passes_1khz_across_hops():
    dc = ics.StreamingDCBlock(SR, 30.0)
    n = SR * 2
    x = np.full(n, 4.0e-6) + tone(1000, 2.0, amp=0.2)
    whole = dc.process(x)
    dc2 = ics.StreamingDCBlock(SR, 30.0)
    chunked = np.concatenate([dc2.process(x[i:i + HOP48]) for i in range(0, n, HOP48)])
    assert np.array_equal(whole, chunked)  # state across hops: no seam discontinuity
    tail = slice(SR, n)
    assert abs(float(np.mean(whole[tail]))) < 1e-9  # static offset gone
    ref = tone(1000, 2.0, amp=0.2)[tail]
    assert rms_db(whole[tail]) == pytest.approx(rms_db(ref), abs=0.02)
    # Seam continuity: block boundary sample step is no larger than interior steps.
    b = HOP48 * 20
    assert abs(chunked[b] - chunked[b - 1]) <= 1.05 * np.max(np.abs(np.diff(chunked[b - 50:b + 50])))


def test_stereo_adapter_blocks_mems_dc_offset_per_ear():
    left = tone(1000, 2.0, amp=0.2)
    right = tone(1000, 2.0, amp=0.2)
    _, _, out = run_stereo(frames_of(left, right, dc_l=3.6e-6, dc_r=4.35e-6))
    hops = [h for _, h in out][10:]
    for ear in ("left", "right"):
        cat = np.concatenate([getattr(h, ear) for h in hops])
        assert abs(float(np.mean(cat))) < 1e-7
        assert rms_db(cat) == pytest.approx(rms_db(tone(1000, 1.0, sr=16000, amp=0.2)), abs=0.05)


# ---------------------------------------------------------------- 3. decimation


def test_stereo_decimator_design_passes_in_band_and_stops_above_8khz():
    h = ics.design_stereo_decimator()
    assert len(h) % 2 == 1 and np.allclose(h, h[::-1])
    assert h.sum() == pytest.approx(1.0)
    f = np.fft.rfftfreq(65536, 1.0 / SR)
    H = 20 * np.log10(np.abs(np.fft.rfft(h, 65536)) + 1e-15)
    assert H[f <= 6000].min() > -0.1
    assert H[f >= 8000].max() < -45.0
    assert H[np.argmin(abs(f - 12000))] < -45.0


def test_streaming_3to1_decimation_preserves_1khz_and_rejects_12khz_alias_across_hops():
    secs = 2.0
    inband = tone(1000, secs, amp=0.2)
    alias = tone(12000, secs, amp=0.2)
    _, _, a = run_stereo(frames_of(inband, inband))
    _, _, b = run_stereo(frames_of(alias, alias))
    la = np.concatenate([h.left for _, h in a][5:])
    lb = np.concatenate([h.left for _, h in b][5:])
    assert all(len(h.left) == len(h.right) == len(h.mono) == HOP16 for _, h in a)
    assert rms_db(la) == pytest.approx(rms_db(tone(1000, 1.0, sr=16000, amp=0.2)), abs=0.05)
    # 12 kHz would fold to 4 kHz at 16 kHz; it must be strongly attenuated instead.
    assert rms_db(lb) < rms_db(la) - 45.0
    spec = np.abs(np.fft.rfft(la * np.hanning(len(la))))
    freqs = np.fft.rfftfreq(len(la), 1.0 / 16000)
    assert freqs[int(np.argmax(spec))] == pytest.approx(1000.0, abs=5.0)
    # No seam glitches: hop-boundary steps stay within the tone's own slope.
    cat = np.concatenate([h.left for _, h in a][5:])
    d = np.abs(np.diff(cat))
    bounds = d[HOP16 - 1::HOP16]
    assert bounds.max() <= 1.05 * d.max()


# ---------------------------------------------------------------- 4. stereo handoff


def test_stereo_lr_isolation_and_handoff_to_hop_tee_and_bank():
    left = tone(1000, 1.8, amp=0.4)
    quiet = np.zeros_like(left)
    tee = HopTee(provenance="hardware", source_path="hw:ics43434_stereo")
    bus = ics.FakeI2SPCMBus(frames_of(left, quiet))
    ad = ics.ICS43434Stereo48kAdapter(bus, hop_tee=tee)
    sub = tee.subscribe("stream_b")
    assert ad.connect() is True
    for _ in range(ics.WAKING_HUSH_HOPS):
        assert ad.step().marker == ics.EAR_OPENED
    out = []
    for _ in range(25):
        st = ad.step()
        if not st.ok:
            break
        out.append((st, ad.last_stereo_hop))
    recs = sub.drain()
    assert recs[0].is_gap and recs[0].reason == "EAR_OPENED"
    assert [r.hop_index for r in recs] == list(range(len(recs)))
    recs = recs[1:]
    assert len(out) >= 20 and len(recs) == len(out)
    for (s, h), r in zip(out, recs):
        assert r.ok and r.header.provenance == "hardware"
        assert r.header.source_path == "hw:ics43434_stereo"
        assert r.hop.dtype == np.float64 and len(r.hop) == HOP16
        assert np.array_equal(r.hop, h.mono)  # the teed hop is exactly the mono mix
    assert [r.hop_index for r in recs] == list(range(1, len(recs) + 1))
    for s, h in out[5:]:
        assert s.provenance == "hardware" and s.source_path == "hw:ics43434_stereo"
        assert s.pattern["provenance"] == "hardware"
        assert h.left.dtype == h.right.dtype == h.mono.dtype == np.float64
        assert h.sample_rate == 16000
        assert rms_db(h.left) > rms_db(h.right) + 40.0  # sound only in Ch 0 (left ear)
        assert np.allclose(h.mono, 0.5 * (h.left + h.right))
        assert "voicing_periodicity" in s.pattern["contour"]
        core.assert_activation_pattern_contract(s.pattern)
    voiced = [s.pattern["contour"]["voicing_periodicity"] for s, _ in out[5:]]
    assert min(voiced) > 0.8
    assert ad.bank_tick == len(out)

    # Right ear only.
    _, _, outr = run_stereo(frames_of(quiet, left))
    h = outr[-1][1]
    assert rms_db(h.right) > rms_db(h.left) + 40.0


def test_single_ear_dropout_keeps_live_ear_in_mono_and_both_dead_faults():
    left = tone(1000, 1.5, amp=0.4)
    n = len(left)
    dead = np.zeros(n, dtype=np.int32)
    live_r = ics.pack_s32_24in32(left) + dither(n, 9)
    fr = np.stack([dead, live_r], axis=1)
    _, _, out = run_stereo(fr)
    assert len(out) > 10
    s, h = out[-1]
    assert h.left_live is False and h.right_live is True
    assert h.ears_present == ["hw:ics43434_right"]
    assert np.array_equal(h.mono, h.right)  # live ear not halved by the dead one
    assert s.pattern["hold"] == core.HOLD_PRESENT

    both = np.stack([dead, dead], axis=1)
    bus = ics.FakeI2SPCMBus(np.concatenate([frames_of(left, left)[:HOP48 * (3 + 5)], both]))
    ad = ics.ICS43434Stereo48kAdapter(bus)
    assert ad.connect() is True
    for _ in range(ics.WAKING_HUSH_HOPS):
        assert ad.step().marker == ics.EAR_OPENED
    steps = [ad.step() for _ in range(6)]
    bad = [s for s in steps if not s.ok]
    assert bad and bad[0].reason == ResidualReason.INVALID_READING
    assert ad.last_stereo_hop is None


def test_stereo_faults_do_not_advance_bank_and_mono_adapter_unchanged():
    left = tone(1000, 0.5, amp=0.3)
    bus = ics.FakeI2SPCMBus(frames_of(left, left), script=[None, "overrun", "overrun"])
    ad = ics.ICS43434Stereo48kAdapter(bus)
    assert ad.connect() is True
    s = ad.step()
    assert not s.ok and s.reason == ResidualReason.READ_ERROR
    assert ad.bank_tick == 0
    # Existing single-ear adapter still works at 16 kHz and 48 kHz.
    for rate in (16000, 48000):
        x = tone(1000, 1.0, sr=rate, amp=0.3)
        q = dither(len(x))
        b = ics.FakeI2SPCMBus(np.stack([ics.pack_s32_24in32(x) + q, q], 1))
        mono = ics.ICS43434CaptureAdapter(b, channel="left", bus_sample_rate=rate)
        assert mono.connect() is True
        st = mono.step()
        assert st.ok and st.source_path == "hw:ics43434_left"


def test_hl_constants_pinned():
    # H-l pinned by Bob 2026-12-28 (was placeholder -70.0 / 0.5).
    assert core.FLOOR_DB == -65.0
    assert core.THETA_ON == 0.28


# ---------------------------------------------------------------- 5. AfferentBus map


def test_afferent_bus_loads_stereo_auditory_map_identity_only():
    assert STEREO_MAP.is_file()
    text = STEREO_MAP.read_text(encoding="utf-8")
    assert "sndrpigooglevoi" in text and "GPIO16" in text
    enum = FakeDeviceEnumerator(EARS)
    bus = AfferentBus(map_path=STEREO_MAP, enumerator=enum)
    by_id = {e.device_id: e for e in bus.entries}
    assert set(by_id) == set(EARS)
    for e in EARS:
        assert by_id[e].organ_class == "auditory"
        assert by_id[e].stub_id == "ics43434_stereo"
    assert by_id[EARS[0]].body_site == "ear_left"
    assert by_id[EARS[1]].body_site == "ear_right"

    evs = bus.poll()
    assert {e.device_id for e in evs if e.kind == "appeared"} == set(EARS)
    assert bus.reserved_device_ids("ics43434_stereo", organ_class="auditory") == sorted(EARS)
    assert bus.wrap_reader("ics43434_stereo", organ_class="auditory") is None

    enum.present = [EARS[1]]  # left ear drops out
    evs = bus.poll()
    assert [e.device_id for e in evs if e.kind == "gone"] == [EARS[0]]
    assert bus.reserved_device_ids("ics43434_stereo", organ_class="auditory") == [EARS[1]]
    assert bus.site_ready("ear_right") is True
    assert bus.site_ready("ear_left") is False
    assert not any(isinstance(e, Stimulus) for e in bus.events)
    assert not any(hasattr(e, "modality") for e in bus.events)


def test_parked_afferent_map_still_empty():
    parked = RK_ROOT / "configs" / "afferent_map.yaml"
    bus = AfferentBus(map_path=parked, enumerator=FakeDeviceEnumerator(EARS))
    assert bus.entries == []
