"""Live touch-only hardware runs pass only real wired senses into feel().

Bob's 2026-12-27 `--live` bench (configs/front_fsr_4ch_live.yaml, 4 FSR pads, no
temperature / airflow / respiration sensor wired) still delivered a virtual
`whole_body` "cool, light breeze" (source ambient_temp) and breath_depth ~0.6.

Root cause: the Saddle drive ran the VirtualSensorSimulator every tick and
(1) merge_feel_cache padded the feel-cache with virtual sensations whenever at
least one pad was felt, and (2) fed virtual stimuli (synthetic DHT ambient_temp /
body_temp, motion, body_state_summary) into kernel.step, which raised arousal and
state_summary carried the breeze + environmental_temp. breath_depth came from the
background simulated "autonomic" reflex surfaced by SensoryCortex.

Fixture buses only. Green says the software keeps virtual theater out of a live
hardware seat. It says nothing about flesh.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from reflexkernel.abstraction.hardware import FakeAINBus, HardwareSensorReader
from reflexkernel.config import load_config
from reflexkernel.kernel import ReflexKernel
from reflexkernel.perception.afferent_bus import FakeDeviceEnumerator
from reflexkernel.perception.hardware_sensor import HardwareSensor

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from reflexkernel.interface.server import create_app  # noqa: E402

RK_ROOT = Path(__file__).resolve().parents[1]
MAP_4CH = RK_ROOT / "configs" / "front_fsr_4ch_map.yaml"
LIVE_4CH = RK_ROOT / "configs" / "front_fsr_4ch_live.yaml"
SIM_ONLY = RK_ROOT / "configs" / "sim_only.yaml"

DEVICE_IDS = [f"i2c1:0x48:ain{i}" for i in range(4)]
SITES = [
    "torso_front",
    "torso_lower_front",
    "torso_upper_left_chest",
    "torso_upper_right_chest",
]
REST = [-8, -8, -8, -7]
H = {"X-API-Key": "reflexkernel-dev"}


def _live_kernel(bus: FakeAINBus):
    cfg = load_config(LIVE_4CH, overrides={"perception": {"afferent": {"map_path": str(MAP_4CH)}}})
    kernel = ReflexKernel(cfg)
    kernel.start()
    hs = kernel.perception.get("hardware")
    assert isinstance(hs, HardwareSensor)
    reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
    assert reader.connect(bus=bus)
    kernel.afferent.enumerator = FakeDeviceEnumerator(list(DEVICE_IDS))
    kernel.afferent.bind_live_reader("hardware_pad", reader)
    return kernel


def _client(kernel) -> TestClient:
    return TestClient(create_app(kernel=kernel))


def _experience(c: TestClient) -> Dict[str, Any]:
    return c.get("/api/v1/experience", params={"force": "true"}, headers=H).json()


def _sensations(c: TestClient) -> Dict[str, Any]:
    return c.get("/api/v1/sensations", headers=H).json()


def _assert_no_synthetic(payload: Any, *, allow_zone_rollup: bool = False) -> None:
    text = json.dumps(payload).lower()
    assert "breeze" not in text
    assert "ambient_temp" not in text
    assert "body_temp" not in text
    if not allow_zone_rollup:
        assert '"zone": "whole_body"' not in text


def _zones(sens: List[Dict[str, Any]]) -> List[str]:
    return [s.get("zone") for s in sens]


def test_live_rest_emits_no_synthetic_ambient_in_feel():
    bus = FakeAINBus(REST)
    kernel = _live_kernel(bus)
    try:
        with _client(kernel) as c:
            for _ in range(6):  # several ticks, including autonomic reflex periods
                exp = _experience(c)
                sens = _sensations(c)
                state = c.get("/api/v1/state", headers=H).json()
                assert sens["sensations"] == []
                assert (exp.get("experience") or {}).get("salient_sensations") == []
                _assert_no_synthetic(exp)
                _assert_no_synthetic(sens)
                _assert_no_synthetic(state)
                summary = sens.get("state_summary") or {}
                assert summary.get("environmental_temp") is None
                assert summary.get("dominant_zone") is None
                ap = (exp.get("experience") or {}).get("activation_pattern") or {}
                line = (ap.get("meta") or {}).get("feel_line") or ""
                assert "breath_depth" not in line and "autonomic" not in line
                assert "breath_depth" not in json.dumps(exp.get("experience", {}).get("reflex_activity"))
    finally:
        kernel.stop()



def _counts_for(channel: int, value: int = 16000) -> List[int]:
    counts = list(REST)
    counts[channel] = value
    return counts


def test_live_contact_on_each_site_is_honest_and_afterglow_has_no_breeze():
    for ch, site in enumerate(SITES):
        bus = FakeAINBus(REST)
        kernel = _live_kernel(bus)
        try:
            with _client(kernel) as c:
                for _ in range(2):
                    _experience(c)
                for i, v in enumerate(_counts_for(ch)):
                    bus.counts[i] = v
                exp = _experience(c)
                sens = _sensations(c)["sensations"]
                assert _zones(sens) == [site], (site, sens)
                assert sens[0]["source_features"] == [f"fsr.{ch}"]
                salient = (exp.get("experience") or {}).get("salient_sensations") or []
                assert site in _zones(salient)
                _assert_no_synthetic(exp)
                _assert_no_synthetic(sens)

                # release: afterglow lingers on the same site, still no synthetic breeze
                for i, v in enumerate(REST):
                    bus.counts[i] = v
                saw_afterglow = False
                for _ in range(4):
                    sens = _sensations(c)["sensations"]
                    exp = _experience(c)
                    assert set(_zones(sens)) <= {site}
                    if sens and sens[0].get("temporal_quality") == "lingering":
                        saw_afterglow = True
                        assert "afterglow" in sens[0]["description"].lower()
                    _assert_no_synthetic(sens)
                    _assert_no_synthetic(exp)
                assert saw_afterglow, f"{site}: afterglow should linger after release"
        finally:
            kernel.stop()


def test_live_feel_never_reports_simulated_breath():
    bus = FakeAINBus(REST)
    kernel = _live_kernel(bus)
    try:
        with _client(kernel) as c:
            bus.counts[2] = 16000
            seen_autonomic = False
            for _ in range(8):
                exp = _experience(c)
                if any(a.get("kind") == "autonomic" for a in kernel.get_state().get("last_actions") or []):
                    seen_autonomic = True
                e = exp.get("experience") or {}
                assert "autonomic" not in (e.get("reflex_activity") or [])
                line = ((e.get("activation_pattern") or {}).get("meta") or {}).get("feel_line") or ""
                assert "breath_depth" not in line
            assert seen_autonomic, "fixture should exercise the simulated autonomic reflex"
    finally:
        kernel.stop()


def test_simulation_mode_keeps_virtual_ambient_theater():
    """Sim-only (no hardware seat) keeps the virtual lane, including ambient sensations."""
    kernel = ReflexKernel(load_config(SIM_ONLY))
    kernel.start()
    try:
        assert kernel.perception.get("hardware") is None
        with _client(kernel) as c:
            found = False
            for _ in range(10):
                sens = _sensations(c)
                if any("ambient_temp" in (s.get("source_features") or []) for s in sens["sensations"]):
                    found = True
                if (sens.get("state_summary") or {}).get("environmental_temp") is not None:
                    found = True
            assert found, "simulation mode should still produce virtual ambient sensations"
    finally:
        kernel.stop()
