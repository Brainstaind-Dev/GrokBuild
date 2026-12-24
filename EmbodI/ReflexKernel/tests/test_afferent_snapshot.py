"""Read-only, localhost-only GET /api/v1/afferent/snapshot for the LAN bench."""

from __future__ import annotations
from pathlib import Path

import pytest

from reflexkernel.abstraction.hardware import ADS1115_CONFIG_AIN, FakeAINBus
from reflexkernel.perception.ceiling_sitting import describe_full_press
from reflexkernel.perception.rest_sitting import describe_sitting

from reflexkernel.config import load_config
from reflexkernel.kernel import ReflexKernel
from reflexkernel.abstraction.hardware import HardwareSensorReader
from reflexkernel.perception.afferent_bus import FakeDeviceEnumerator
from reflexkernel.perception.hardware_sensor import HardwareSensor

RK_ROOT = Path(__file__).resolve().parents[1]
MAP_4CH = RK_ROOT / "configs" / "front_fsr_4ch_map.yaml"
LIVE_4CH = RK_ROOT / "configs" / "front_fsr_4ch_live.yaml"
DEVICE_IDS = ["i2c1:0x48:ain0", "i2c1:0x48:ain1", "i2c1:0x48:ain2", "i2c1:0x48:ain3"]
SITES = ["torso_front", "torso_lower_front", "torso_upper_left_chest", "torso_upper_right_chest"]


def _make_4ch_kernel(bus):
    cfg = load_config(LIVE_4CH, overrides={"perception": {"afferent": {"map_path": str(MAP_4CH)}}})
    kernel = ReflexKernel(cfg)
    kernel.start()
    hs = kernel.perception.get("hardware")
    assert isinstance(hs, HardwareSensor)
    reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
    assert reader.connect(bus=bus)
    kernel.afferent.enumerator = FakeDeviceEnumerator(list(DEVICE_IDS))
    kernel.afferent.bind_live_reader("hardware_pad", reader)
    return kernel, hs, None

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from reflexkernel.interface.server import create_app  # noqa: E402

SNAP = "/api/v1/afferent/snapshot"


def _setup(counts):
    bus = FakeAINBus(list(counts))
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
    app = create_app(kernel, kernel.cfg.interface.server)
    headers = {"X-API-Key": kernel.cfg.interface.server.api_key}
    return bus, kernel, hs, app, headers


def test_snapshot_requires_api_key():
    _, kernel, _, app, _ = _setup([-8, -8, -8, -7])
    with TestClient(app) as client:
        assert client.get(SNAP).status_code == 401
        assert client.get(SNAP, headers={"X-API-Key": "wrong"}).status_code == 401


def test_snapshot_rejects_non_loopback_client():
    _, kernel, _, app, headers = _setup([-8, -8, -8, -7])
    with TestClient(app, client=("192.168.12.50", 51000)) as client:
        r = client.get(SNAP, headers=headers)
        assert r.status_code == 403
    with TestClient(app, client=("127.0.0.1", 51000)) as client:
        assert client.get(SNAP, headers=headers).status_code == 200


def test_snapshot_is_exempt_from_rate_limit():
    _, kernel, _, app, headers = _setup([-8, -8, -8, -7])
    assert kernel.cfg.interface.server.enable_rate_limit is True
    with TestClient(app) as client:
        codes = [client.get(SNAP, headers=headers).status_code for _ in range(200)]
    assert set(codes) == {200}
    assert 429 not in codes


def test_snapshot_does_not_step_kernel_or_change_cached_state():
    _, kernel, hs, app, headers = _setup([-8, 24426, -8, -7])
    with TestClient(app) as client:
        client.get("/api/v1/sensations", headers=headers)  # populate caches once
        tick_before = kernel.state.tick
        before = [(r.channel, r.raw_counts, r.state, r.force) for r in hs.last_records]
        sens_before = [s.to_dict() if hasattr(s, "to_dict") else s for s in kernel.get_last_sensations()]
        for _ in range(50):
            assert client.get(SNAP, headers=headers).status_code == 200
        assert kernel.state.tick == tick_before
        after = [(r.channel, r.raw_counts, r.state, r.force) for r in hs.last_records]
        assert after == before
        sens_after = [s.to_dict() if hasattr(s, "to_dict") else s for s in kernel.get_last_sensations()]
        assert sens_after == sens_before
        # Contrast: the legacy sensations GET does step the kernel.
        client.get("/api/v1/sensations", headers=headers)
        assert kernel.state.tick > tick_before


def test_snapshot_matches_last_sense_tick_for_four_channels():
    bus, kernel, hs, app, headers = _setup([-8, -8, -8, -7])
    with TestClient(app) as client:
        for ch, val in enumerate([-8, 24426, -8, 30000]):
            bus.set_channel(ch, val)
        client.get("/api/v1/sensations", headers=headers)
        recs = list(hs.last_records)
        j = client.get(SNAP, headers=headers).json()
    assert j["ok"] is True and j["ts"]
    seats = j["seats"]
    assert [s["seat"] for s in seats] == SITES
    assert [s["channel"] for s in seats] == [0, 1, 2, 3]
    assert [s["device_id"] for s in seats] == DEVICE_IDS
    for s, r in zip(seats, recs):
        assert s["raw"] == r.raw_counts
        assert s["force"] == r.force
        assert s["residual"] == r.state.value
        assert s["rest_status"] == r.rest_status.value
        assert s["clipped"] == r.clipped
    by = {s["seat"]: s for s in seats}
    assert by["torso_lower_front"]["residual"] == "PRESENT"
    assert by["torso_lower_front"]["raw"] == 24426
    assert by["torso_lower_front"]["in_sensations"] is True
    assert by["torso_lower_front"]["clipped"] is True
    assert by["torso_upper_right_chest"]["clipped"] is True
    assert by["torso_front"]["residual"] == "QUIET"
    assert by["torso_front"]["rest_status"] == "WITNESSED"
    assert by["torso_front"]["in_sensations"] is False
    assert isinstance(j["sensations"], list)
    assert "feel_line" in j["feel"] and "zones" in j["feel"]
    for k in ("arousal", "valence", "dominant"):
        assert k in j["feel"]


def test_snapshot_tracks_new_ticks_without_driving_them():
    bus, kernel, hs, app, headers = _setup([-8, -8, -8, -7])
    with TestClient(app) as client:
        client.get("/api/v1/sensations", headers=headers)
        j0 = client.get(SNAP, headers=headers).json()
        assert {s["seat"]: s for s in j0["seats"]}["torso_front"]["residual"] == "QUIET"
        bus.set_channel(0, 22612)
        tick = kernel.state.tick
        j1 = client.get(SNAP, headers=headers).json()
        # Still the cached read: snapshot did not poll the sensor itself.
        assert kernel.state.tick == tick
        assert {s["seat"]: s for s in j1["seats"]}["torso_front"]["residual"] == "QUIET"
        kernel.step()
        j2 = client.get(SNAP, headers=headers).json()
        a0 = {s["seat"]: s for s in j2["seats"]}["torso_front"]
        assert a0["residual"] == "PRESENT" and a0["raw"] == 22612
