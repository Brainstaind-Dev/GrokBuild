"""Live stereo ears on a separate auditory path."""
from __future__ import annotations

import time

import numpy as np

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.config import load_config
from reflexkernel.perception.live_auditory_path import (
    REASON_EARS_ABSENT,
    STATUS_ABSENT,
    STATUS_CLOSED,
    STATUS_LISTENING,
    LiveAuditoryPath,
)
from reflexkernel.kernel import ReflexKernel

SR = 48000
HOP48 = 2400


def tone_frames(hops: int, amp: float = 0.3) -> np.ndarray:
    t = np.arange(hops * HOP48) / SR
    left = amp * np.sin(2 * np.pi * 440 * t + 0.2)
    right = amp * np.sin(2 * np.pi * 660 * t + 0.4)
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


def wait_until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


CARDS = """ 0 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0
 1 [Headphones     ]: bcm2835_headphon - bcm2835 Headphones
 2 [sndrpigooglevoi]: simple-card - snd_rpi_googlevoicehat_soundcar
"""

DEVICES = [
    {"index": 0, "name": "default", "max_input_channels": 0},
    {"index": 1, "name": "Headphones: bcm2835 (hw:1,0)", "max_input_channels": 2},
    {
        "index": 4,
        "name": "snd_rpi_googlevoicehat_soundcar: Google voiceHAT SoundCard HiFi voicehat-hifi-0 (hw:2,0)",
        "max_input_channels": 2,
    },
]


def test_card_id_resolves_to_portaudio_input_not_a_fixed_index():
    assert ics.ALSA_CARD_NAME == "sndrpigooglevoi"
    assert ics.alsa_card_index(CARDS) == 2
    assert ics.portaudio_input_for_card(DEVICES, 2) == 4
    index, why = ics.resolve_live_ear_device(cards_text=CARDS, devices=DEVICES)
    assert why is None and index == 4

    moved = CARDS.replace(" 2 [sndrpigooglevoi]", " 3 [sndrpigooglevoi]")
    moved_devices = [
        DEVICES[0],
        {
            "index": 7,
            "name": "snd_rpi_googlevoicehat_soundcar: Google voiceHAT (plughw:3,0)",
            "max_input_channels": 2,
        },
    ]
    index, why = ics.resolve_live_ear_device(cards_text=moved, devices=moved_devices)
    assert why is None and index == 7


def test_missing_card_or_ambiguous_input_is_absent():
    index, why = ics.resolve_live_ear_device(cards_text=" 0 [Headphones]: x\n", devices=DEVICES)
    assert index is None and "sndrpigooglevoi" in why
    dup = DEVICES + [{
        "index": 5,
        "name": "snd_rpi_googlevoicehat_soundcar: other (hw:2,0)",
        "max_input_channels": 2,
    }]
    index, why = ics.resolve_live_ear_device(cards_text=CARDS, devices=dup)
    assert index is None and why is not None


def test_ears_config_is_opt_in_and_live_touch_config_stays_off():
    base = load_config("configs/front_fsr_4ch_live.yaml")
    ears = load_config("configs/front_fsr_4ch_live_ears.yaml")
    assert base.perception.live_auditory.enabled is False
    assert ears.perception.live_auditory.enabled is True
    assert ears.perception.afferent.map_path == base.perception.afferent.map_path
    assert ears.perception.hardware.fsr_channels == base.perception.hardware.fsr_channels


def test_hops_reach_auditory_consumer_and_hush_runs_on_start():
    bus = ics.FakeI2SPCMBus(tone_frames(20))
    path = LiveAuditoryPath(bus=bus)
    st = path.start()
    assert st.state == STATUS_LISTENING
    assert path.adapter is not None
    assert path.adapter.source_path == "hw:ics43434_stereo"
    assert wait_until(lambda: path.adapter.bank_tick >= 2)
    records = path.hop_tee.snapshot_stream_a()
    assert records[0].reason == "EAR_OPENED"
    assert records[0].pattern is None
    assert path.hush_markers == ics.WAKING_HUSH_HOPS
    felt = [r for r in records if r.ok]
    assert felt
    assert all(r.pattern is not None for r in felt)
    assert all(r.header.source_path == "hw:ics43434_stereo" for r in records)
    path.stop()


def test_absent_device_is_reported_and_no_audio_is_invented():
    path = LiveAuditoryPath(resolve=lambda: (None, "ALSA card sndrpigooglevoi not found"))
    st = path.start()
    assert st.state == STATUS_ABSENT
    assert st.reason == "ALSA card sndrpigooglevoi not found"
    assert path.adapter is None
    recs = path.hop_tee.snapshot_stream_a()
    assert len(recs) == 1
    assert recs[0].reason == REASON_EARS_ABSENT
    assert recs[0].pattern is None
    assert recs[0].header.source_path == "hw:ics43434_stereo"
    path.stop()

    busy = ics.FakeI2SPCMBus(tone_frames(4), fail_open=True)
    path2 = LiveAuditoryPath(bus=busy)
    st2 = path2.start()
    assert st2.state == STATUS_ABSENT
    assert path2.adapter is None
    recs2 = path2.hop_tee.snapshot_stream_a()
    assert recs2[0].reason == REASON_EARS_ABSENT
    assert all(r.pattern is None for r in recs2)
    path2.stop()


def test_sound_does_not_land_on_afferent_bus_or_feel_or_touch_sensation():
    kernel = ReflexKernel.from_config_path("configs/front_fsr_4ch_live.yaml")
    try:
        kernel.start()
        before = list(kernel.get_last_sensations() or [])
        bus = ics.FakeI2SPCMBus(tone_frames(16, amp=0.5))
        path = LiveAuditoryPath(bus=bus)
        assert path.start().state == STATUS_LISTENING
        assert wait_until(lambda: path.adapter.bank_tick >= 1)
        kernel.step()
        after = list(kernel.get_last_sensations() or [])
        assert len(after) == len(before)
        for s in after:
            modality = getattr(s, "modality", None)
            text = str(getattr(modality, "value", modality)).lower()
            assert "audio" not in text
        if kernel.afferent is not None:
            events = list(getattr(kernel.afferent, "events", []) or [])
            assert not any("ics43434" in str(getattr(e, "device_id", "")) for e in events)
        path.stop()
    finally:
        kernel.stop()


def test_clean_close_stops_thread_and_closes_bus():
    bus = ics.FakeI2SPCMBus(tone_frames(20))
    path = LiveAuditoryPath(bus=bus)
    assert path.start().state == STATUS_LISTENING
    assert wait_until(lambda: path.steps >= 1)
    st = path.stop()
    assert st.state == STATUS_CLOSED
    assert path._thread is None
    assert bus.is_open is False
    assert path.adapter.connected is False
