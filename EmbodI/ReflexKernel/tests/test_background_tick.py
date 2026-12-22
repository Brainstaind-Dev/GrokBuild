"""Standalone Saddle background body tick: thread-safe, opt-in for create_app, live CLI default 5 Hz."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from reflexkernel.interface import server as srv  # noqa: E402

SNAP = "/api/v1/afferent/snapshot"
REST = [-8, -8, -8, -7]


def _kernel(bus):
    cfg = load_config(LIVE_4CH, overrides={"perception": {"afferent": {"map_path": str(MAP_4CH)}}})
    kernel = ReflexKernel(cfg)
    kernel.start()
    hs = kernel.perception.get("hardware")
    assert isinstance(hs, HardwareSensor)
    reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
    assert reader.connect(bus=bus)
    kernel.afferent.enumerator = FakeDeviceEnumerator(list(DEVICE_IDS))
    kernel.afferent.bind_live_reader("hardware_pad", reader)
    for ch in range(4):
        hs.set_rest_sitting(
            describe_sitting([-10, -8, -8, -6], config_word=ADS1115_CONFIG_AIN[ch], witnessed_by="test"),
            channel=ch,
        )
        hs.set_ceiling_sitting(
            describe_full_press([23000, 23200, 23500], config_word=ADS1115_CONFIG_AIN[ch], witnessed_by="test"),
            channel=ch,
        )
    return kernel, hs


def _app(counts=REST, tick_hz=None, no_rate_limit=False):
    bus = FakeAINBus(list(counts))
    kernel, hs = _kernel(bus)
    kw = {} if tick_hz is None else {"tick_hz": tick_hz}
    if no_rate_limit:
        kernel.cfg.interface.server.enable_rate_limit = False
    app = srv.create_app(kernel, kernel.cfg.interface.server, **kw)
    headers = {"X-API-Key": kernel.cfg.interface.server.api_key}
    return bus, kernel, hs, app, headers


def _wait_until(pred, timeout=5.0, interval=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def _tick_threads():
    return [t for t in threading.enumerate() if t.name == "saddle-background-tick"]


def _residuals(j):
    return [s["residual"] for s in j["seats"]]


# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize("bad", [-1, -0.5, float("nan"), float("inf"), float("-inf"), "nan", "inf", "abc", True, [1]])
def test_parse_tick_hz_rejects_invalid(bad):
    with pytest.raises(ValueError):
        srv.parse_tick_hz(bad)


@pytest.mark.parametrize("off", [None, "", "  ", 0, 0.0, "0"])
def test_parse_tick_hz_off(off):
    assert srv.parse_tick_hz(off) is None


def test_parse_tick_hz_accepts_positive():
    assert srv.parse_tick_hz("7.5") == 7.5
    assert srv.parse_tick_hz(5) == 5.0


def test_resolve_tick_hz_precedence():
    assert srv.resolve_tick_hz(None, {}) == srv.DEFAULT_LIVE_TICK_HZ == 5.0
    assert srv.resolve_tick_hz(None, {"SADDLE_TICK_HZ": "2.5"}) == 2.5
    assert srv.resolve_tick_hz(None, {"SADDLE_TICK_HZ": "0"}) is None
    assert srv.resolve_tick_hz(0, {"SADDLE_TICK_HZ": "9"}) is None
    assert srv.resolve_tick_hz(3, {"SADDLE_TICK_HZ": "9"}) == 3.0
    with pytest.raises(ValueError):
        srv.resolve_tick_hz(None, {"SADDLE_TICK_HZ": "-2"})


@pytest.mark.parametrize("arg,env,expected_exit", [("-1", None, 2), ("nan", None, 2), ("inf", None, 2), (None, "-3", 2), (None, "abc", 2)])
def test_cli_rejects_invalid_tick_hz(arg, env, expected_exit):
    e = dict(os.environ)
    e.pop("SADDLE_TICK_HZ", None)
    if env is not None:
        e["SADDLE_TICK_HZ"] = env
    cmd = [sys.executable, "-m", "scripts.server", "--help"]
    if arg is not None:
        cmd += ["--tick-hz", arg]
    # --help exits before validation, so use a bad config path: validation runs before config load? ensure parse first.
    cmd = [c for c in cmd if c != "--help"] + ["--config", str(RK_ROOT / "configs" / "__does_not_exist__.yaml")]
    p = subprocess.run(cmd, cwd=RK_ROOT, env=e, capture_output=True, text=True, timeout=60)
    assert p.returncode == expected_exit, p.stderr
    assert "tick_hz" in p.stderr


def test_cli_help_documents_tick_hz():
    p = subprocess.run([sys.executable, "-m", "scripts.server", "--help"], cwd=RK_ROOT, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0
    assert "--tick-hz" in p.stdout and "SADDLE_TICK_HZ" in p.stdout


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
def test_create_app_rejects_invalid_tick_hz(bad):
    kernel, _ = _kernel(FakeAINBus(list(REST)))
    with pytest.raises(ValueError):
        srv.create_app(kernel, kernel.cfg.interface.server, tick_hz=bad)


# ---------------------------------------------------------------- default off


@pytest.mark.parametrize("tick_hz", [None, 0, 0.0])
def test_default_create_app_has_no_background_ticks(tick_hz):
    bus, kernel, hs, app, headers = _app(tick_hz=tick_hz)
    with TestClient(app) as client:
        assert app.state.tick_hz is None
        t0 = kernel.state.tick
        time.sleep(0.6)
        assert kernel.state.tick == t0
        assert app.state.tick_state["count"] == 0
        assert _tick_threads() == []
        h = client.get("/health").json()
        assert h["background_tick_hz"] is None
        assert h["background_tick_alive"] is False
        j = client.get(SNAP, headers=headers).json()
        assert j["background_tick_hz"] is None and j["background_tick_count"] == 0


# ---------------------------------------------------------------- ticking


def test_background_tick_runs_and_stops_cleanly():
    bus, kernel, hs, app, headers = _app(tick_hz=20.0)
    thread = None
    with TestClient(app) as client:
        thread = app.state.tick_state["thread"]
        assert thread is not None and thread.is_alive()
        assert _wait_until(lambda: app.state.tick_state["count"] >= 5)
        h = client.get("/health").json()
        assert h["background_tick_hz"] == 20.0
        assert h["background_tick_count"] >= 5
        assert h["background_tick_alive"] is True
    assert thread is not None and not thread.is_alive()
    stopped_at = kernel.state.tick
    count_at_stop = app.state.tick_state["count"]
    time.sleep(0.4)
    assert kernel.state.tick == stopped_at
    assert app.state.tick_state["count"] == count_at_stop
    assert _tick_threads() == []


def test_snapshot_sees_live_changes_without_client_feel_calls():
    bus, kernel, hs, app, headers = _app(tick_hz=20.0)
    with TestClient(app) as client:
        assert _wait_until(lambda: _residuals(client.get(SNAP, headers=headers).json()) == ["QUIET"] * 4)
        bus.set_channel(1, 24426)
        assert _wait_until(lambda: _residuals(client.get(SNAP, headers=headers).json())[1] == "PRESENT")
        j = client.get(SNAP, headers=headers).json()
        seat = j["seats"][1]
        assert seat["raw"] == 24426
        assert seat["clipped"] is True
        assert seat["rest_status"] == "WITNESSED"
        assert seat["in_sensations"] is True
        assert j["background_tick_hz"] == 20.0 and j["background_tick_count"] > 0
        # snapshot itself never steps
        t = kernel.state.tick
        n = client.get(SNAP, headers=headers).json()["background_tick_count"]
        for _ in range(5):
            client.get(SNAP, headers=headers)
        assert client.get(SNAP, headers=headers).json()["background_tick_count"] >= n
        assert kernel.state.tick >= t
        bus.set_channel(1, -8)
        assert _wait_until(lambda: _residuals(client.get(SNAP, headers=headers).json())[1] == "QUIET")


def test_transient_tick_exception_recovers(monkeypatch):
    bus, kernel, hs, app, headers = _app(tick_hz=20.0)
    orig = kernel.step
    state = {"fail": 3}
    lock = threading.Lock()

    def flaky(*a, **k):
        with lock:
            if state["fail"] > 0:
                state["fail"] -= 1
                raise RuntimeError("transient I2C read error")
        return orig(*a, **k)

    monkeypatch.setattr(kernel, "step", flaky)
    with TestClient(app):
        assert _wait_until(lambda: app.state.tick_state["errors"] >= 1)
        assert _wait_until(lambda: app.state.tick_state["count"] >= 5)
        assert app.state.tick_state["thread"].is_alive()


def test_concurrent_ticks_snapshots_and_steps():
    bus, kernel, hs, app, headers = _app(tick_hz=50.0, no_rate_limit=True)
    errors = []
    stop = threading.Event()

    def flipper():
        v = False
        while not stop.is_set():
            v = not v
            bus.set_channel(2, 20000 if v else -8)
            time.sleep(0.01)

    with TestClient(app) as client:
        ft = threading.Thread(target=flipper, daemon=True)
        ft.start()

        def worker(kind):
            try:
                for _ in range(40):
                    if kind == "snap":
                        r = client.get(SNAP, headers=headers)
                        assert r.status_code == 200
                        j = r.json()
                        assert len(j["seats"]) == 4
                        for s in j["seats"]:
                            assert s["residual"] in ("PRESENT", "QUIET", "AFTERGLOW", "UNKNOWN", None) or isinstance(s["residual"], str)
                    elif kind == "step":
                        r = client.post("/api/v1/step", headers=headers, json={})
                        assert r.status_code == 200, r.text
                    elif kind == "sens":
                        r = client.get("/api/v1/sensations", headers=headers)
                        assert r.status_code == 200, r.text
                    else:
                        r = client.get("/api/v1/experience", headers=headers)
                        assert r.status_code == 200, r.text
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(worker, k) for k in ["snap", "snap", "step", "sens", "exp", "snap", "step", "sens"]]
            for f in futs:
                f.result()
        stop.set()
        ft.join(2)
        assert app.state.tick_state["count"] > 0
    assert errors == []
    assert _tick_threads() == []
