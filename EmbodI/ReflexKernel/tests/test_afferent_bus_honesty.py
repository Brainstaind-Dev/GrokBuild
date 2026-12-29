"""H-af / H-ag / H-ah: AfferentBus & Tick-Door honesty.

a1: mapped + approved touch device present, no bound live reader -> wrap_reader() is None
    (never FixturePadBus) under the default allow_fixture_fallback=False.
a2: opt-in allow_fixture_fallback=True (test-only) keeps PR1 fixture behavior, provenance "fixture".
a3: 100 fast kernel ticks consult the enumerator only at the decoupled cadence, and never open
    a competing SMBus handle while a live HardwareSensorReader polls.
a4: holding out one site (torso_upper_right_chest, ain3) leaves ain0..ain2 live and bound.
a5: organ_class="auditory" (hw:ics43434_left/right) resolves through reserved_device_ids() and
    wrap_reader(stub_id="ics43434_stereo", organ_class="auditory"); no touch collision, no Stimulus.
Plus: kernel bind_live_reader wiring and legacy AudioSensor cleanup.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import yaml

from reflexkernel.abstraction.hardware import FakeAINBus, HardwareSensorReader
from reflexkernel.config import load_config
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.afferent_bus import (
    ADS1115ChannelEnumerator,
    AfferentBus,
    FakeDeviceEnumerator,
    FixturePadBus,
)
from reflexkernel.perception.hardware_sensor import HardwareSensor
from reflexkernel.types import ResidualReason, ResidualState, Stimulus

RK_ROOT = Path(__file__).resolve().parents[1]
MAP_4CH = RK_ROOT / "configs" / "front_fsr_4ch_map.yaml"
LIVE_4CH = RK_ROOT / "configs" / "front_fsr_4ch_live.yaml"
SIM = RK_ROOT / "configs" / "sim_only.yaml"

DEVICE_IDS = [f"i2c1:0x48:ain{i}" for i in range(4)]
SITES = ["torso_front", "torso_lower_front", "torso_upper_left_chest", "torso_upper_right_chest"]
DID = DEVICE_IDS[0]
EARS = ["hw:ics43434_left", "hw:ics43434_right"]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class CountingEnumerator:
    def __init__(self, present):
        self.present = list(present)
        self.calls = 0

    def enumerate(self):
        self.calls += 1
        return list(self.present)


def _touch_rows():
    return [
        {
            "device_id": d,
            "organ_class": "touch",
            "stub_id": "hardware_pad",
            "body_site": s,
            "approved_by": "human",
            "approved_at": "2026-12-20",
        }
        for d, s in zip(DEVICE_IDS, SITES)
    ]


def _ear_rows():
    return [
        {
            "device_id": e,
            "organ_class": "auditory",
            "stub_id": "ics43434_stereo",
            "body_site": site,
            "approved_by": "human",
            "approved_at": "2026-12-27",
        }
        for e, site in zip(EARS, ["ear_left", "ear_right"])
    ]


def _write_map(path: Path, entries) -> Path:
    path.write_text(yaml.safe_dump({"version": 1, "entries": entries}, sort_keys=False), encoding="utf-8")
    return path


def _kernel_4ch(bus_counts=None, afferent_extra=None):
    aff = {"map_path": str(MAP_4CH)}
    aff.update(afferent_extra or {})
    cfg = load_config(LIVE_4CH, overrides={"perception": {"afferent": aff}})
    kernel = ReflexKernel(cfg)
    kernel.start()
    hs = kernel.perception.get("hardware")
    assert isinstance(hs, HardwareSensor)
    reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
    assert reader.connect(bus=FakeAINBus(list(bus_counts or [23234, 24426, 24374, 23672])))
    enum = CountingEnumerator(DEVICE_IDS)
    kernel.afferent.enumerator = enum
    kernel.afferent.bind_live_reader("hardware_pad", reader)
    return kernel, hs, reader, enum


# ---------------------------------------------------------------- a1
def test_a1_default_no_fixture_fallback_returns_none(tmp_path):
    m = _write_map(tmp_path / "map.yaml", _touch_rows()[:1])
    bus = AfferentBus(map_path=m, enumerator=FakeDeviceEnumerator([DID]))
    assert bus.allow_fixture_fallback is False
    bus.fixture_units[DID] = 0.7
    bus.poll()
    assert bus.reserved_device_ids("hardware_pad") == [DID]
    wrapped = bus.wrap_reader("hardware_pad")
    assert wrapped is None
    assert not isinstance(wrapped, FixturePadBus)


def test_a1_kernel_default_mapped_seat_without_live_reader_stays_disconnected(tmp_path):
    m = _write_map(tmp_path / "map.yaml", _touch_rows()[:1])
    k = ReflexKernel.from_config_path(
        SIM,
        overrides={
            "perception": {
                "enabled_sensors": ["hardware"],
                "hardware": {"enabled": True, "fail_open": True},
                "afferent": {"enabled": True, "map_path": str(m), "poll_interval_s": 0.0},
                "simulation": {"auto_events": False, "interactive": False},
            }
        },
    )
    bus = k.afferent
    assert bus.allow_fixture_fallback is False
    bus.enumerator = FakeDeviceEnumerator([DID])
    bus.fixture_units[DID] = 0.7
    hw = k.perception.get("hardware")
    k.start()
    try:
        k.step()
        assert not isinstance(hw._backend, FixturePadBus)
        assert hw._backend is None  # owned seat, no live reader -> unbound
        assert hw.poll() == []  # fixture 0.7 never rides as flesh
        rec = hw.last_records[0]
        assert rec.state in (ResidualState.NOT_REACHED, ResidualState.NOT_THERE)
    finally:
        k.stop()


# ---------------------------------------------------------------- a2
def test_a2_opt_in_fixture_fallback_preserves_fixture_with_distinct_provenance(tmp_path):
    m = _write_map(tmp_path / "map.yaml", _touch_rows()[:1])
    bus = AfferentBus(map_path=m, enumerator=FakeDeviceEnumerator([DID]))
    bus.fixture_units[DID] = 0.7
    bus.poll()
    wrapped = bus.wrap_reader("hardware_pad", allow_fixture_fallback=True)
    assert isinstance(wrapped, FixturePadBus)
    assert wrapped.provenance == "fixture" and wrapped.is_fixture is True
    assert wrapped.read_all() == {"fsr": [0.7, 0.0, 0.0, 0.0]}

    bus2 = AfferentBus(map_path=m, enumerator=FakeDeviceEnumerator([DID]), allow_fixture_fallback=True)
    bus2.poll()
    assert isinstance(bus2.wrap_reader("hardware_pad"), FixturePadBus)

    # A bound live reader always wins over the fixture, even with opt-in.
    live = object()
    bus2.bind_live_reader("hardware_pad", live)
    assert bus2.wrap_reader("hardware_pad") is live
    assert not hasattr(live, "provenance") or live.provenance != "fixture"


# ---------------------------------------------------------------- a3
def test_a3_poll_cadence_decoupled_on_bus():
    clk = Clock()
    enum = CountingEnumerator(DEVICE_IDS)
    bus = AfferentBus(map_path=MAP_4CH, enumerator=enum, poll_interval_s=5.0, clock=clk)
    for _ in range(100):
        bus.poll()
        clk.t += 0.01
    assert enum.calls == 1
    clk.t += 5.0
    bus.poll()
    assert enum.calls == 2
    bus.poll(force=True)
    assert enum.calls == 3
    bus.poll_interval_s = 0.0
    bus.poll()
    bus.poll()
    assert enum.calls == 5


def test_a3_kernel_100_ticks_enumerate_at_cadence_and_no_competing_smbus(monkeypatch):
    opened: list = []

    class SpySMBus:
        def __init__(self, bus_id):
            opened.append(bus_id)

        def read_i2c_block_data(self, addr, reg, n):
            return [0x80, 0x83]

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "smbus2", types.SimpleNamespace(SMBus=SpySMBus))

    kernel, hs, reader, _ = _kernel_4ch()  # default kernel cadence (5.0 s placeholder)
    # The kernel's own boot connect() may open the reader's own handle once; not a competitor.
    boot_opens = len(opened)
    assert kernel.afferent.poll_interval_s == 5.0
    clk = Clock()
    kernel.afferent._clock = clk
    kernel.afferent._last_poll_t = None
    live_enum = ADS1115ChannelEnumerator(bus_id=1, address=0x48, channels=(0, 1, 2, 3))
    calls = {"n": 0}
    real_enum = live_enum.enumerate

    def counting():
        calls["n"] += 1
        return real_enum()

    live_enum.enumerate = counting  # type: ignore[method-assign]
    kernel.afferent.enumerator = live_enum

    try:
        for _ in range(100):
            kernel.step()
            clk.t += 0.02  # 100 ticks over 2 s < 5 s interval
        assert calls["n"] == 1, calls
        # The topology enumerator never opened its own SMBus: the live reader owns the chip.
        assert len(opened) == boot_opens
        assert isinstance(hs._backend, HardwareSensorReader)
        assert hs._backend is reader
        assert all(r.state is ResidualState.PRESENT for r in hs.last_records)

        clk.t += 5.0
        kernel.step()
        assert calls["n"] == 2
        assert len(opened) == boot_opens
    finally:
        kernel.stop()


def test_a3_live_enumerator_without_bound_reader_still_probes_chip(monkeypatch):
    opened: list = []

    class SpySMBus:
        def __init__(self, bus_id):
            opened.append(bus_id)

        def read_i2c_block_data(self, addr, reg, n):
            return [0x80, 0x83]

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "smbus2", types.SimpleNamespace(SMBus=SpySMBus))
    bus = AfferentBus(map_path=MAP_4CH, enumerator=ADS1115ChannelEnumerator())
    bus.poll()
    assert opened == [1]
    assert bus.reserved_device_ids("hardware_pad") == DEVICE_IDS


# ---------------------------------------------------------------- a4
def test_a4_hold_out_one_site_keeps_neighbors_live():
    kernel, hs, reader, enum = _kernel_4ch(afferent_extra={"poll_interval_s": 0.0})
    bus = kernel.afferent
    try:
        kernel.step()
        assert isinstance(hs._backend, HardwareSensorReader)
        assert all(r.state is ResidualState.PRESENT for r in hs.last_records)

        bus.hold_out_site("torso_upper_right_chest")
        kernel.step()
        # Whole backend stays bound: no all-or-nothing drop.
        assert hs._backend is reader
        recs = hs.last_records
        for ch in (0, 1, 2):
            assert recs[ch].site == SITES[ch]
            assert recs[ch].state is ResidualState.PRESENT, (ch, recs[ch])
        # ain3 lane is held out on its own: absent / not delivered, not a fake zero.
        assert recs[3].site == "torso_upper_right_chest"
        assert recs[3].state is ResidualState.NOT_THERE
        assert recs[3].reason is ResidualReason.NOT_ENUMERATED
        assert recs[3].force is None

        # Chip ACK vs per-site readiness are distinct.
        assert bus.chip_ack_present("i2c1:0x48:ain3") is True
        r3 = bus.site_readiness("torso_upper_right_chest")
        assert r3["chip_ack"] is True and r3["held_out"] is True and r3["ready"] is False
        for s in SITES[:3]:
            assert bus.site_ready(s) is True
        assert bus.reserved_device_ids("hardware_pad") == DEVICE_IDS[:3]
        assert bus.reserved_device_ids("hardware_pad", include_held_out=True) == DEVICE_IDS

        # Stimuli from the held-out lane are not emitted; neighbors still are.
        zones = {s.data.get("zone") for s in hs.poll()}
        assert "torso_upper_right_chest" not in zones
        assert set(SITES[:3]) <= zones

        bus.release_site("torso_upper_right_chest")
        kernel.step()
        assert hs.last_records[3].state is ResidualState.PRESENT
    finally:
        kernel.stop()


def test_a4_config_held_out_sites_and_missing_site_does_not_blind_neighbors():
    kernel, hs, reader, enum = _kernel_4ch(
        afferent_extra={"poll_interval_s": 0.0, "held_out_sites": ["torso_upper_right_chest"]}
    )
    try:
        kernel.step()
        assert hs._backend is reader
        assert [r.state for r in hs.last_records] == [ResidualState.PRESENT] * 3 + [ResidualState.NOT_THERE]
    finally:
        kernel.stop()

    # ain3 drops off enumeration (still chip-level ids for others): neighbors stay bound.
    kernel, hs, reader, enum = _kernel_4ch(afferent_extra={"poll_interval_s": 0.0})
    try:
        kernel.step()
        enum.present = DEVICE_IDS[:3]
        kernel.step()
        assert hs._backend is reader
        assert [r.state for r in hs.last_records][:3] == [ResidualState.PRESENT] * 3
        assert hs.last_records[3].state is ResidualState.NOT_THERE
        assert kernel.afferent.chip_ack_present("i2c1:0x48:ain3") is False
    finally:
        kernel.stop()


# ---------------------------------------------------------------- a5
def test_a5_auditory_organ_class_identity_only(tmp_path):
    m = _write_map(tmp_path / "map.yaml", _touch_rows() + _ear_rows())
    enum = FakeDeviceEnumerator(DEVICE_IDS + EARS)
    bus = AfferentBus(map_path=m, enumerator=enum)
    evs = bus.poll()
    appeared = {e.device_id: e for e in evs if e.kind == "appeared"}
    assert set(EARS) <= set(appeared)
    assert all(appeared[e].disposition == "reserved" for e in EARS)

    assert bus.reserved_device_ids("ics43434_stereo", organ_class="auditory") == sorted(EARS)
    assert bus.reserved_device_ids("hardware_pad") == DEVICE_IDS
    # No collision across organ classes / stubs.
    assert bus.reserved_device_ids("ics43434_stereo", organ_class="touch") == []
    assert bus.reserved_device_ids("hardware_pad", organ_class="auditory") == []

    wrapped = bus.wrap_reader(stub_id="ics43434_stereo", organ_class="auditory")
    assert wrapped is None  # identity only; no reader bound, and never a pad fixture
    assert bus.wrap_reader(stub_id="ics43434_stereo", organ_class="auditory", allow_fixture_fallback=True) is None
    assert not any(isinstance(e, Stimulus) for e in bus.events)
    assert not any(hasattr(e, "modality") for e in bus.events)

    beat = bus.poll()
    assert {e.device_id for e in beat if e.kind == "heartbeat_ok"} >= set(EARS)

    # Single-ear dropout: left gone, right stays present.
    enum.present = DEVICE_IDS + [EARS[1]]
    evs = bus.poll()
    gone = [e for e in evs if e.kind == "gone"]
    assert [e.device_id for e in gone] == [EARS[0]]
    assert any(e.kind == "heartbeat_lost" and e.device_id == EARS[0] for e in evs)
    assert bus.reserved_device_ids("ics43434_stereo", organ_class="auditory") == [EARS[1]]
    assert bus.site_ready("ear_right") is True
    assert bus.site_ready("ear_left") is False
    assert bus.reserved_device_ids("hardware_pad") == DEVICE_IDS


def test_a5_unmapped_ears_park_and_auditory_never_wraps_touch_seat(tmp_path):
    m = _write_map(tmp_path / "map.yaml", _touch_rows())
    bus = AfferentBus(map_path=m, enumerator=FakeDeviceEnumerator(EARS), allow_fixture_fallback=True)
    evs = bus.poll()
    assert {e.disposition for e in evs if e.kind == "appeared"} == {"parked_unmapped"}
    assert bus.reserved_device_ids("ics43434_stereo", organ_class="auditory") == []
    assert bus.wrap_reader("hardware_pad") is None


# ---------------------------------------------------------------- kernel wiring + audio cleanup
def test_kernel_boot_never_connects_its_reader_and_never_binds_it_live(monkeypatch):
    # Kernel boot does not open I2C, even for the live config and even if connect() would
    # succeed. The live reader is seated only by the explicit live binder.
    calls = []

    def _would_connect(self, bus=None):
        calls.append(bus)
        self._connected = True
        return True

    monkeypatch.setattr(HardwareSensorReader, "connect", _would_connect)
    cfg = load_config(LIVE_4CH, overrides={"perception": {"afferent": {"map_path": str(MAP_4CH)}}})
    k = ReflexKernel(cfg)
    try:
        assert calls == []
        assert k._hardware_reader.connected is False
        assert "hardware_pad" not in k.afferent._live_readers
    finally:
        k.stop()


def test_kernel_does_not_bind_reader_that_never_connected():
    cfg = load_config(LIVE_4CH, overrides={"perception": {"afferent": {"map_path": str(MAP_4CH)}}})
    k = ReflexKernel(cfg)
    try:
        if not k._hardware_reader.connected:  # no ADS1115 on this host
            assert "hardware_pad" not in k.afferent._live_readers
    finally:
        k.stop()


def test_legacy_audio_sensor_not_registered_and_ears_stay_off_stimuli():
    k = ReflexKernel.from_config_path(
        SIM,
        overrides={"perception": {"enabled_sensors": ["simulation", "audio"], "audio": {"enabled": True}}},
    )
    try:
        assert k.perception.get("audio") is None
        assert "audio" not in list(k.perception.active)
        k.start()
        stims = k.perception.collect_all()
        assert not any(getattr(s, "source", "") == "audio" for s in stims)
    finally:
        k.stop()
    # Still importable for older callers (its own import needs PortAudio, absent on CI hosts).
    try:
        from reflexkernel.perception.audio import AudioSensor  # noqa: F401
    except OSError:
        pass  # PortAudio missing on this host; unrelated to registration
