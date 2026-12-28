"""Tests for 4-channel front-torso FSR wired through AfferentBus -> HardwareSensor -> Saddle."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from reflexkernel.abstraction.hardware import (
    ADS1115_CONFIG_AIN,
    FakeAINBus,
    HardwareSensorReader,
)
from reflexkernel.config import load_config
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.afferent_bus import (
    AfferentBus,
    FakeDeviceEnumerator,
    FixturePadBus,
)
from reflexkernel.perception.ceiling_sitting import describe_full_press
from reflexkernel.perception.hardware_sensor import HardwareSensor, merge_feel_cache
from reflexkernel.perception.rest_sitting import describe_sitting
from reflexkernel.types import ResidualReason, ResidualState, RestStatus


RK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = RK_ROOT.parents[1]
MAP_4CH = RK_ROOT / "configs" / "front_fsr_4ch_map.yaml"
LIVE_4CH = RK_ROOT / "configs" / "front_fsr_4ch_live.yaml"

DEVICE_IDS = [
    "i2c1:0x48:ain0",
    "i2c1:0x48:ain1",
    "i2c1:0x48:ain2",
    "i2c1:0x48:ain3",
]
SITES = [
    "torso_front",
    "torso_lower_front",
    "torso_upper_left_chest",
    "torso_upper_right_chest",
]


def _make_4ch_kernel(bus: FakeAINBus, present_ids=None) -> tuple[ReflexKernel, HardwareSensor, FakeDeviceEnumerator]:
    cfg = load_config(
        LIVE_4CH,
        overrides={"perception": {"afferent": {"map_path": str(MAP_4CH), "poll_interval_s": 0.0}}},
    )
    kernel = ReflexKernel(cfg)
    kernel.start()
    hs = kernel.perception.get("hardware")
    assert isinstance(hs, HardwareSensor)
    assert kernel.afferent is not None

    reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
    assert reader.connect(bus=bus)

    enum = FakeDeviceEnumerator(list(DEVICE_IDS if present_ids is None else present_ids))
    kernel.afferent.enumerator = enum
    kernel.afferent.bind_live_reader("hardware_pad", reader)
    return kernel, hs, enum


def test_afferent_bus_binds_and_unbinds_4ch_live_reader():
    bus = FakeAINBus([-8, -8, -8, -7])
    kernel, hs, enum = _make_4ch_kernel(bus)

    kernel.step()
    assert kernel.afferent is not None
    assert kernel.afferent.reserved_device_ids("hardware_pad") == DEVICE_IDS
    assert isinstance(hs._backend, HardwareSensorReader)
    assert [r.site for r in hs.last_records] == SITES
    assert all(r.state is ResidualState.QUIET for r in hs.last_records)

    # All 4 devices disappear -> AfferentBus unbinds HardwareSensor backend cleanly.
    enum.present = []
    kernel.step()
    assert kernel.afferent.reserved_device_ids("hardware_pad") == []
    assert hs._backend is None
    assert all(r.state is ResidualState.NOT_THERE for r in hs.last_records)
    assert all(r.reason is ResidualReason.NOT_ENUMERATED for r in hs.last_records)


def test_each_pad_isolated_zero_crosstalk():
    press_counts = [23234, 24426, 24374, 23672]
    for target_ch, target_site in enumerate(SITES):
        counts = [-8, -8, -8, -7]
        counts[target_ch] = press_counts[target_ch]
        bus = FakeAINBus(counts)
        kernel, hs, _ = _make_4ch_kernel(bus)

        kernel.step()
        recs = hs.last_records
        assert len(recs) == 4
        for ch, rec in enumerate(recs):
            assert rec.channel == ch
            assert rec.site == SITES[ch]
            if ch == target_ch:
                assert rec.state is ResidualState.PRESENT
                assert rec.raw_counts == press_counts[target_ch]
                assert rec.config_word == ADS1115_CONFIG_AIN[ch]
            else:
                assert rec.state is ResidualState.QUIET
                assert rec.raw_counts == counts[ch]
                assert rec.config_word == ADS1115_CONFIG_AIN[ch]

        sens = kernel.get_last_sensations()
        assert len(sens) == 1
        assert sens[0].zone == target_site
        assert sens[0].source_features == [f"fsr.{target_ch}"]
        if target_ch == 0:
            assert "sternum" in sens[0].description


def test_all_four_pads_pressed_simultaneously_not_truncated():
    bus = FakeAINBus([23234, 24426, 24374, 23672])
    kernel, hs, _ = _make_4ch_kernel(bus)

    kernel.step()
    sens = kernel.get_last_sensations()
    assert [s.zone for s in sens] == SITES
    assert [s.source_features for s in sens] == [["fsr.0"], ["fsr.1"], ["fsr.2"], ["fsr.3"]]

    merged = merge_feel_cache(sens, [], max_count=max(3, len(sens)), physical_seat=True)
    assert [s.zone for s in merged] == SITES


def test_per_channel_rest_and_ceiling_sittings_with_config_word():
    bus = FakeAINBus([-8, 24426, -8, 23672])
    kernel, hs, _ = _make_4ch_kernel(bus)

    for ch in range(4):
        hs.set_rest_sitting(
            describe_sitting([-10, -8, -8, -6], config_word=ADS1115_CONFIG_AIN[ch], witnessed_by="test"),
            channel=ch,
        )
        hs.set_ceiling_sitting(
            describe_full_press([23000, 23200, 23500], config_word=ADS1115_CONFIG_AIN[ch], witnessed_by="test"),
            channel=ch,
        )

    kernel.step()
    recs = hs.last_records
    for ch, rec in enumerate(recs):
        assert rec.rest_status is RestStatus.WITNESSED
        assert rec.config_word == ADS1115_CONFIG_AIN[ch]
    assert recs[0].clipped is False
    assert recs[1].clipped is True
    assert recs[2].clipped is False
    assert recs[3].clipped is True
    assert recs[0].rest_departure == 0.0

    # Config-word mismatch on channel 2 only
    bus.config_words[2] = 0xC383
    kernel.step()
    assert hs.last_records[2].rest_status is RestStatus.CONFIG_MISMATCH
    assert hs.last_records[0].rest_status is RestStatus.WITNESSED


def test_per_channel_fault_isolation_non_number_and_read_error():
    # NaN on channel 2 must NOT blank channels 0, 1, 3 or fake 0.0
    bus = FakeAINBus({0: 20000, 1: -8, 2: float("nan"), 3: 18000})
    kernel, hs, _ = _make_4ch_kernel(bus)

    kernel.step()
    recs = hs.last_records
    assert recs[0].state is ResidualState.PRESENT
    assert recs[1].state is ResidualState.QUIET
    assert recs[2].state is ResidualState.FAULT
    assert recs[2].reason is ResidualReason.INVALID_READING
    assert recs[2].force is None
    assert recs[3].state is ResidualState.PRESENT

    zones = [s.zone for s in kernel.get_last_sensations()]
    assert zones == ["torso_front", "torso_upper_right_chest"]

    # +/-inf on channel 2 also INVALID_READING
    bus.set_channel(2, float("inf"))
    kernel.step()
    assert hs.last_records[2].state is ResidualState.FAULT
    assert hs.last_records[2].reason is ResidualReason.INVALID_READING
    assert hs.last_records[2].force is None

    # Per-channel read error on channel 2 marks ONLY channel 2 as READ_ERROR
    bus.set_channel(2, -8)
    bus.set_error(2, OSError("mux glitch on ain2"))
    kernel.step()
    recs = hs.last_records
    assert recs[0].state is ResidualState.PRESENT
    assert recs[1].state is ResidualState.QUIET
    assert recs[2].state is ResidualState.FAULT
    assert recs[2].reason is ResidualReason.READ_ERROR
    assert recs[2].force is None
    assert recs[3].state is ResidualState.PRESENT

    # Recover channel 2 -> returns cleanly to QUIET
    bus.set_error(2, None)
    kernel.step()
    assert hs.last_records[2].state is ResidualState.QUIET


def test_saddle_endpoints_expose_all_four_pads():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from reflexkernel.interface.server import create_app

    bus = FakeAINBus([23234, 24426, 24374, 23672])
    kernel, _, _ = _make_4ch_kernel(bus)
    app = create_app(kernel, kernel.cfg.interface.server)
    headers = {"X-API-Key": kernel.cfg.interface.server.api_key}

    with TestClient(app) as client:
        r_sens = client.get("/api/v1/sensations", headers=headers)
        assert r_sens.status_code == 200
        sens_zones = [s["zone"] for s in r_sens.json()["sensations"]]
        assert sens_zones == SITES

        r_exp = client.get("/api/v1/experience?force=true", headers=headers)
        assert r_exp.status_code == 200
        exp = r_exp.json()["experience"]
        exp_zones = [s["zone"] for s in exp["salient_sensations"]]
        assert len(exp_zones) >= 3
        assert set(exp_zones).issubset(set(SITES))


def test_backwards_compat_default_1ch_and_pr1_fixture_pad_bus():
    # Default 1-channel HardwareSensor still marks channels 1-3 as CHANNEL_ABSENT
    hs1 = HardwareSensor({"fail_open": True})
    hs1.poll()
    assert hs1.fsr_channels == 1
    assert hs1.sites == ("torso_front",)
    assert hs1.last_records[0].site == "torso_front"
    for ch in (1, 2, 3):
        assert hs1.last_records[ch].reason is ResidualReason.CHANNEL_ABSENT

    # PR1 FixturePadBus still returned when no live reader is registered
    pr1_map = RK_ROOT / "configs" / "pr1_saddle_map.yaml"
    enum = FakeDeviceEnumerator(["i2c1:0x48:ain0"])
    bus = AfferentBus(map_path=pr1_map, enumerator=enum)
    bus.poll()
    wrapped = bus.wrap_reader("hardware_pad", allow_fixture_fallback=True)  # H-af: explicit test-only opt-in
    assert isinstance(wrapped, FixturePadBus)
    assert wrapped.provenance == "fixture"


def test_live_fsr4_smoke_script_dry_run():
    script = REPO_ROOT / "HIAgent" / "scripts" / "live_fsr4_touch_to_mind.py"
    assert script.is_file()
    proc = subprocess.run(
        [sys.executable, str(script), "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr} | stdout: {proc.stdout}"
    assert "DRY_RUN_OK" in proc.stdout
    for site in SITES:
        assert site in proc.stdout
