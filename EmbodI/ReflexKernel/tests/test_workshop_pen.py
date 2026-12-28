"""Naming-room pen. Fixture only. Diagnostics are not feel."""

from __future__ import annotations

from pathlib import Path

from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.afferent_bus import FakeDeviceEnumerator, load_organ_map
from reflexkernel.perception.workshop_pen import WorkshopPen, _FEEL_KEYS

CFG = Path(__file__).resolve().parents[1] / "configs" / "sim_only.yaml"
DID = "i2c1:0x48:ain0"


def _pen(tmp_path, present=None) -> WorkshopPen:
    return WorkshopPen(tmp_path / "room.yaml", present=present if present is not None else [DID])


def _kernel(map_path: Path) -> ReflexKernel:
    return ReflexKernel.from_config_path(
        CFG,
        overrides={
            "perception": {
                "enabled_sensors": ["hardware"],
                "hardware": {"enabled": True, "fail_open": True},
                "afferent": {
                    "enabled": True,
                    "fail_open": True,
                    "map_path": str(map_path),
                    # PR1 fixture rehearsal: explicit test-only opt-in (H-af); per-tick topology (H-ag).
                    "allow_fixture_fallback": True,
                    "poll_interval_s": 0.0,
                },
                "simulation": {"auto_events": False, "interactive": False},
            }
        },
    )


def test_view_is_diagnostics_not_feel(tmp_path):
    view = _pen(tmp_path).view()
    assert _FEEL_KEYS.isdisjoint(view.keys())
    assert view["board"][0]["verbs"]["confirm"]["allowed"] is True
    assert view["board"][0]["verbs"]["park"]["allowed"] is False
    assert "ACK" in view["board"][0]["talk"]


def test_confirm_free_site_wraps_existing_seat(tmp_path):
    pen = _pen(tmp_path)
    out = pen.confirm(DID, "touch", "hardware_pad", "torso_front", notes="fixture")
    assert out["ok"] is True
    rows = load_organ_map(pen.map_path, fail_open=False)
    assert rows[0].approved_by == "hi"
    assert rows[0].device_id == DID
    k = _kernel(pen.map_path)
    bus = k.afferent
    bus.enumerator = FakeDeviceEnumerator([DID])
    bus.fixture_units[DID] = 0.7
    hw = k.perception.get("hardware")
    k.start()
    try:
        k.step()
        stims = hw.poll()
        assert stims and abs(float(stims[0].data["value"]) - 0.7) < 1e-9
        assert not any(hasattr(e, "modality") for e in bus.events)
        assert list(k.perception.active).count("hardware") == 1
    finally:
        k.stop()


def test_park_clears_bind_and_seat_stays_empty(tmp_path):
    pen = _pen(tmp_path)
    pen.confirm(DID, "touch", "hardware_pad", "torso_front")
    assert pen.park(DID)["ok"] is True
    assert load_organ_map(pen.map_path, fail_open=False) == []
    k = _kernel(pen.map_path)
    bus = k.afferent
    bus.enumerator = FakeDeviceEnumerator([DID])
    bus.fixture_units[DID] = 0.9
    hw = k.perception.get("hardware")
    k.start()
    try:
        k.step()
        assert hw.poll() == []
        appeared = [e for e in bus.events if e.kind == "appeared"]
        assert appeared and appeared[0].disposition == "parked_unmapped"
    finally:
        k.stop()


def test_override_within_touch_keeps_one_row(tmp_path):
    pen = _pen(tmp_path)
    pen.confirm(DID, "touch", "hardware_pad", "torso_front")
    out = pen.override(DID, organ_class="proprio", notes="same seat")
    assert out["ok"] is True
    rows = load_organ_map(pen.map_path, fail_open=False)
    assert len(rows) == 1
    assert rows[0].organ_class == "proprio"
    assert rows[0].body_site == "torso_front"


def test_sight_on_tick_seat_rejects(tmp_path):
    pen = _pen(tmp_path)
    out = pen.confirm(DID, "sight", "hardware_pad", "torso_front")
    assert out["ok"] is False
    assert load_organ_map(pen.map_path, fail_open=False) == []
    pen.confirm(DID, "touch", "hardware_pad", "torso_front")
    again = pen.override(DID, organ_class="hearing")
    assert again["ok"] is False
    assert load_organ_map(pen.map_path, fail_open=False)[0].organ_class == "touch"


def test_confirm_occupied_site_rejects(tmp_path):
    pen = _pen(tmp_path, present=[DID, "i2c1:0x49:ain0"])
    pen.confirm(DID, "touch", "hardware_pad", "torso_front")
    out = pen.confirm("i2c1:0x49:ain0", "touch", "hardware_pad", "torso_front")
    assert out["ok"] is False
    assert out["disposition"] == "parked_site_occupied"
    rows = load_organ_map(pen.map_path, fail_open=False)
    assert len(rows) == 1
    assert rows[0].device_id == DID
