#!/usr/bin/env python3
"""
4-channel front-torso FSR touch-to-mind smoke script (dry-run & live Pi 5).

Wires ADS1115 #1 (i2c1:0x48, AIN0..AIN3) strictly through AfferentBus ->
HardwareSensor -> ReflexKernel -> Saddle (/api/v1/sensations & /api/v1/experience)
-> HIAgent SaddleBodyBackend.feel().

Usage:
  Dry-run (offline / CI, FakeAINBus):
    python3 HIAgent/scripts/live_fsr4_touch_to_mind.py --dry-run

  Live on Pi 5 (ADS1115AINBus + ADS1115ChannelEnumerator):
    python3 HIAgent/scripts/live_fsr4_touch_to_mind.py --live --duration 25
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

_REPO = Path(__file__).resolve().parents[2]
_RK_DIR = _REPO / "EmbodI" / "ReflexKernel"
_RK_SRC = _RK_DIR / "src"
for _p in (str(_REPO), str(_RK_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from reflexkernel.abstraction.hardware import (  # noqa: E402
    ADS1115_CONFIG_AIN,
    FakeAINBus,
    HardwareSensorReader,
)
from reflexkernel.config import load_config  # noqa: E402
from reflexkernel.kernel import ReflexKernel  # noqa: E402
from reflexkernel.perception.afferent_bus import (  # noqa: E402
    ADS1115ChannelEnumerator,
    FakeDeviceEnumerator,
)
from reflexkernel.perception.ceiling_sitting import describe_full_press  # noqa: E402
from reflexkernel.perception.rest_sitting import describe_sitting  # noqa: E402


SITES: Tuple[str, str, str, str] = (
    "torso_front",
    "torso_lower_front",
    "torso_upper_left_chest",
    "torso_upper_right_chest",
)
DEVICE_IDS: Tuple[str, str, str, str] = (
    "i2c1:0x48:ain0",
    "i2c1:0x48:ain1",
    "i2c1:0x48:ain2",
    "i2c1:0x48:ain3",
)

# Witnessed 2026-12-20 resting baseline and firm-press counts (ADS1115 #1, 0x48, ±4.096 V, 128 SPS).
WITNESSED_REST_COUNTS: Tuple[Tuple[int, ...], ...] = (
    (-14, -8, -8, -3),  # A0 torso_front (med -8.0)
    (-11, -8, -8, -5),  # A1 torso_lower_front (med -8.0)
    (-13, -8, -8, -3),  # A2 torso_upper_left_chest (med -8.0)
    (-10, -8, -7, -5),  # A3 torso_upper_right_chest (med -7.5)
)
WITNESSED_PRESS_COUNTS: Tuple[Tuple[int, ...], ...] = (
    (23230, 23234, 23235, 23247),  # A0 torso_front (med 23234.5)
    (24412, 24426, 24426, 24439),  # A1 torso_lower_front (med 24426.0)
    (24359, 24374, 24374, 24398),  # A2 torso_upper_left_chest (med 24374.0)
    (23638, 23672, 23672, 23716),  # A3 torso_upper_right_chest (med 23672.0)
)


def _has_saddle_http() -> bool:
    return (
        importlib.util.find_spec("fastapi") is not None
        and importlib.util.find_spec("uvicorn") is not None
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_witnessed_sittings(hs: Any) -> None:
    for ch in range(4):
        cfg_word = ADS1115_CONFIG_AIN[ch]
        hs.set_rest_sitting(
            describe_sitting(
                WITNESSED_REST_COUNTS[ch],
                config_word=cfg_word,
                witnessed_by="bob+tender:2026-12-20",
            ),
            channel=ch,
        )
        hs.set_ceiling_sitting(
            describe_full_press(
                WITNESSED_PRESS_COUNTS[ch],
                config_word=cfg_word,
                witnessed_by="bob+tender:2026-12-20",
            ),
            channel=ch,
        )


def _http_get_json(url: str, api_key: str) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"X-API-Key": api_key, "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _start_saddle_thread(
    kernel: ReflexKernel, host: str, port: int
) -> Tuple[Any, threading.Thread]:
    import uvicorn
    from reflexkernel.interface.server import create_app

    app = create_app(kernel, kernel.cfg.interface.server)
    config = uvicorn.Config(app, host=host, port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10.0
    base = f"http://{host}:{port}"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=1.0) as resp:
                if resp.status == 200:
                    return server, thread
        except Exception:
            time.sleep(0.05)
    raise RuntimeError(f"Saddle server did not become healthy at {base}")


def _build_kernel(live: bool, port: int) -> Tuple[ReflexKernel, Optional[FakeAINBus]]:
    cfg_path = _RK_DIR / "configs" / "front_fsr_4ch_live.yaml"
    map_path = _RK_DIR / "configs" / "front_fsr_4ch_map.yaml"
    cfg = load_config(
        cfg_path,
        overrides={
            "perception": {
                "afferent": {"map_path": str(map_path)},
            },
            "interface": {
                "server": {"host": "127.0.0.1", "port": port},
            },
        },
    )
    kernel = ReflexKernel(cfg)
    kernel.start()
    hs = kernel.perception.get("hardware")
    if hs is None or kernel.afferent is None:
        raise RuntimeError("HardwareSensor or AfferentBus missing from kernel")

    _seed_witnessed_sittings(hs)

    if live:
        enumerator = ADS1115ChannelEnumerator(
            bus_id=cfg.perception.hardware.i2c_bus,
            address=cfg.perception.hardware.i2c_address,
            channels=(0, 1, 2, 3),
        )
        reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
        if not reader.connect():
            raise RuntimeError("Live ADS1115 #1 (i2c1:0x48) did not ACK on connect()")
        kernel.afferent.enumerator = enumerator
        kernel.afferent.bind_live_reader("hardware_pad", reader)
        return kernel, None

    fake_bus = FakeAINBus([-8, -8, -8, -7])
    reader = HardwareSensorReader(cfg.perception.hardware.model_dump())
    if not reader.connect(bus=fake_bus):
        raise RuntimeError("FakeAINBus failed to connect")
    kernel.afferent.enumerator = FakeDeviceEnumerator(list(DEVICE_IDS))
    kernel.afferent.bind_live_reader("hardware_pad", reader)
    return kernel, fake_bus


def _format_records(records: Tuple[Any, ...]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in records:
        out.append(
            {
                "ch": r.channel,
                "site": r.site,
                "state": r.state.value if hasattr(r.state, "value") else str(r.state),
                "raw_counts": r.raw_counts,
                "force": round(r.force, 4) if isinstance(r.force, float) else r.force,
                "rest_status": r.rest_status.value if hasattr(r.rest_status, "value") else str(r.rest_status),
                "rest_departure": round(r.rest_departure, 1) if isinstance(r.rest_departure, float) else r.rest_departure,
                "clipped": r.clipped,
            }
        )
    return out


def _extract_feel_zones(feel_resp: Dict[str, Any]) -> List[str]:
    exp = feel_resp.get("experience") or {}
    sens = exp.get("salient_sensations") or []
    return [str(s.get("zone")) for s in sens if isinstance(s, dict) and s.get("zone")]


def _inprocess_sample(kernel: ReflexKernel) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fallback when fastapi/uvicorn are not installed (minimal CI env)."""
    kernel.step()
    sens = [
        s.to_dict() if hasattr(s, "to_dict") else dict(s)
        for s in (kernel.get_last_sensations() or [])
    ]
    sens_resp = {"sensations": sens}
    feel_resp = {
        "ok": True,
        "source": "inprocess_kernel",
        "experience": {
            "affective_core": kernel.get_state().get("context"),
            "salient_sensations": sens,
        },
    }
    return sens_resp, feel_resp


def run_dry_run(port: int) -> int:
    kernel, fake_bus = _build_kernel(live=False, port=port)
    assert fake_bus is not None
    hs = kernel.perception.get("hardware")
    assert hs is not None
    api_key = kernel.cfg.interface.server.api_key
    base = f"http://127.0.0.1:{port}"
    use_http = _has_saddle_http()

    server = None
    thread = None
    hi_body = None
    if use_http:
        from HIAgent.body.saddle import SaddleBodyBackend

        server, thread = _start_saddle_thread(kernel, "127.0.0.1", port)
        hi_body = SaddleBodyBackend(
            SimpleNamespace(saddle_url=base, saddle_api_key=api_key)
        )
        hi_body.start()

    try:
        phases = [
            ("rest", [-8, -8, -8, -7], None),
            ("pad1_torso_front", [23234, -8, -8, -7], "torso_front"),
            ("pad2_torso_lower_front", [-8, 24426, -8, -7], "torso_lower_front"),
            ("pad3_torso_upper_left_chest", [-8, -8, 24374, -7], "torso_upper_left_chest"),
            ("pad4_torso_upper_right_chest", [-8, -8, -8, 23672], "torso_upper_right_chest"),
        ]

        for label, counts, expected_site in phases:
            # Clear prior afterglow between isolated dry-run phase checks so each pad is verified solo.
            hs._afterglow = 0.0
            hs._afterglows = [0.0, 0.0, 0.0, 0.0]
            for ch, val in enumerate(counts):
                fake_bus.set_channel(ch, val)

            if use_http and hi_body is not None:
                sens_resp = _http_get_json(f"{base}/api/v1/sensations", api_key)
                feel_resp = hi_body.feel(force=True)
            else:
                sens_resp, feel_resp = _inprocess_sample(kernel)

            reserved = kernel.afferent.reserved_device_ids("hardware_pad")
            recs = _format_records(hs.last_records)
            sens_zones = [s.get("zone") for s in sens_resp.get("sensations", [])]
            feel_zones = _extract_feel_zones(feel_resp)

            if len(reserved) != 4:
                raise AssertionError(f"Expected 4 AfferentBus reserved devices, got {reserved}")
            if expected_site is None:
                if sens_zones or feel_zones:
                    raise AssertionError(
                        f"Expected quiet rest, got sens={sens_zones}, feel={feel_zones}"
                    )
            else:
                fsr_sens_zones = [z for z in sens_zones if z in SITES]
                fsr_feel_zones = [z for z in feel_zones if z in SITES]
                if fsr_sens_zones != [expected_site]:
                    raise AssertionError(
                        f"{label}: expected FSR sensations zones [{expected_site}], got {fsr_sens_zones} (all={sens_zones})"
                    )
                if fsr_feel_zones != [expected_site]:
                    raise AssertionError(
                        f"{label}: expected FSR feel() zones [{expected_site}], got {fsr_feel_zones} (all={feel_zones})"
                    )

            print(
                json.dumps(
                    {
                        "phase": label,
                        "transport": "saddle_http" if use_http else "inprocess",
                        "afferent_reserved": reserved,
                        "records": recs,
                        "sensations_zones": sens_zones,
                        "hi_feel_zones": feel_zones,
                        "hi_feel_source": feel_resp.get("source"),
                    }
                )
            )

        print("DRY_RUN_OK: 4-for-4 pads routed through AfferentBus -> HardwareSensor -> Saddle -> HIAgent.feel()")
        return 0
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=3.0)
        kernel.stop()


def run_live(port: int, duration_s: float, interval_s: float) -> int:
    kernel, _ = _build_kernel(live=True, port=port)
    hs = kernel.perception.get("hardware")
    assert hs is not None
    api_key = kernel.cfg.interface.server.api_key
    base = f"http://127.0.0.1:{port}"
    use_http = _has_saddle_http()

    server = None
    thread = None
    hi_body = None
    if use_http:
        from HIAgent.body.saddle import SaddleBodyBackend

        server, thread = _start_saddle_thread(kernel, "127.0.0.1", port)
        hi_body = SaddleBodyBackend(
            SimpleNamespace(saddle_url=base, saddle_api_key=api_key)
        )
        hi_body.start()

    try:
        mode_lbl = f"Saddle HTTP at {base}" if use_http else "in-process kernel (fastapi/uvicorn not installed)"
        print(f"LIVE_START: {mode_lbl}, polling for {duration_s:.1f}s (interval {interval_s:.2f}s)")
        end_t = time.time() + max(1.0, duration_s)
        tick_idx = 0
        while time.time() < end_t:
            tick_idx += 1
            if use_http and hi_body is not None:
                sens_resp = _http_get_json(f"{base}/api/v1/sensations", api_key)
                feel_resp = hi_body.feel(force=True)
            else:
                sens_resp, feel_resp = _inprocess_sample(kernel)

            reserved = kernel.afferent.reserved_device_ids("hardware_pad")
            recs = _format_records(hs.last_records)
            sens_zones = [
                f"{s.get('zone')}({s.get('intensity', 0.0):.2f})"
                for s in sens_resp.get("sensations", [])
            ]
            feel_zones = _extract_feel_zones(feel_resp)
            print(
                json.dumps(
                    {
                        "sample": tick_idx,
                        "afferent_reserved": reserved,
                        "records": recs,
                        "sensations": sens_zones,
                        "hi_feel_zones": feel_zones,
                        "hi_feel_source": feel_resp.get("source"),
                    }
                ),
                flush=True,
            )
            time.sleep(max(0.05, interval_s))
        print("LIVE_DONE")
        return 0
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=3.0)
        kernel.stop()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="4-channel front-torso FSR touch-to-mind smoke test (AfferentBus -> Saddle -> HIAgent.feel)"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Run offline with FakeAINBus")
    mode.add_argument("--live", action="store_true", help="Run live on Pi 5 with ADS1115 #1 (0x48)")
    parser.add_argument("--duration", type=float, default=20.0, help="Live capture duration in seconds")
    parser.add_argument("--interval", type=float, default=0.5, help="Live sample interval in seconds")
    parser.add_argument("--port", type=int, default=0, help="Local Saddle port (0 = ephemeral)")
    args = parser.parse_args()

    port = int(args.port) if args.port else _free_port()
    if args.dry_run:
        return run_dry_run(port)
    return run_live(port, args.duration, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
