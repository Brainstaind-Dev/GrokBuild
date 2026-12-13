"""
g1 driver: replay one fixed trace through the seat and emit the FELT output as JSON.

Run it against any source tree:  G1_RK_ROOT=<ReflexKernel dir> PYTHONPATH=<.../src>:<GrokBuild root> python g1_felt_trace.py <out.json>
tests/test_c1_record.py runs it twice (base commit vs working tree) and compares the "felt"
sections byte for byte. The clock is faked, so the output is a pure function of the code.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types as _types
from pathlib import Path
from typing import Any, Dict, List

FELT_FIELDS = ("zone", "intensity", "description", "category", "temporal_quality", "source_features", "ts", "confidence")


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def perf_counter(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


CLOCK = FakeClock()
_FAKE_TIME = _types.SimpleNamespace(perf_counter=CLOCK.perf_counter, sleep=lambda s: None, time=lambda: 0.0)


def _patch_clocks() -> None:
    import reflexkernel.abstraction.hardware as hw
    import reflexkernel.perception.hardware_sensor as hs

    import reflexkernel.abstraction.virtual as vt

    hs.time = _FAKE_TIME
    hw.time = _FAKE_TIME
    vt.time = _FAKE_TIME  # the virtual lane stamps its own sensations


def _ser(sensations: List[Any]) -> List[Dict[str, Any]]:
    out = []
    for s in sensations:
        d = s.model_dump(mode="json") if hasattr(s, "model_dump") else dict(vars(s))
        out.append({k: d.get(k) for k in FELT_FIELDS})
    return out


# (dt seconds since previous poll, step). Same trace for every source tree.
TRACE = [
    (1, ("ok", 0.0)),            # normal quiet
    (1, ("ok", 0.5)),            # press
    (1, ("ok", 0.5)),            # held
    (2, ("ok", 0.0)),            # release: afterglow starts
    (5, ("ok", 0.0)),            # afterglow decays
    (1, ("raise",)),             # single failed read with glow left
    (1, ("ok", 0.0)),            # recovery
    (2, ("raise",)),             # consecutive failed reads
    (2, ("raise",)),
    (2, ("raise",)),
    (2, ("disconnected",)),      # not connected
    (2, ("disconnected",)),
    (2, ("empty",)),             # connected backend answers with nothing
    (2, ("nan",)),               # NaN on channel 0
    (2, ("garbage",)),           # non-numeric on channel 0
    (2, ("nofsr",)),             # packet without fsr
    (60, ("raise",)),            # glow decays out during the failure
    (30, ("raise",)),
    (1, ("ok", 0.0)),            # recovery to quiet
    (1, ("ok", 0.3)),            # fresh press
    (1, ("raise",)),             # failure straight after a press
    (4, ("ok", 0.0)),
    (3, ("unbound",)),           # backend removed
    (3, ("ok", 0.7)),            # rebound and pressing
    (3, ("unbound",)),
]


class ScriptedBackend:
    """Sensor-level backend: speaks the legacy read_all() shape. Same object for every source tree."""

    def __init__(self) -> None:
        self.step: tuple = ("ok", 0.0)

    @property
    def connected(self) -> bool:
        return self.step[0] != "disconnected"

    def read_all(self) -> Dict[str, Any]:
        kind = self.step[0]
        if kind == "raise":
            raise IOError("bus down")
        if kind == "empty":
            return {}
        if kind == "nan":
            return {"fsr": [float("nan"), 0.0, 0.0, 0.0]}
        if kind == "garbage":
            return {"fsr": ["garbage", 0.0, 0.0, 0.0]}
        if kind == "nofsr":
            return {"mpu": {"accel": [0.0, 0.0, 1.0]}}
        return {"fsr": [float(self.step[1]), 0.0, 0.0, 0.0], "ts": CLOCK.t}


def run_sensor_level(tau: float) -> Dict[str, Any]:
    from reflexkernel.perception.hardware_sensor import HardwareSensor

    cache: List[Any] = []
    s = HardwareSensor({"fail_open": True, "afterglow_tau_s": tau})
    s.bind_feel_cache(lambda sens: cache.clear() or cache.extend(sens))
    s.start()
    be = ScriptedBackend()
    felt, stims = [], []
    for dt, step in TRACE:
        CLOCK.advance(dt)
        be.step = step
        s.bind_backend(None if step[0] == "unbound" else be)
        out = s.poll()
        felt.append(_ser(cache))
        stims.append([dict(x.data) for x in out])
    # forced-raw leg (bench inject): press, then NaN, then clear
    s2 = HardwareSensor({"fail_open": True, "afterglow_tau_s": tau})
    cache2: List[Any] = []
    s2.bind_feel_cache(lambda sens: cache2.clear() or cache2.extend(sens))
    s2.start()
    forced = []
    for dt, raw in [(1, {"fsr": [0.6, 0, 0, 0]}), (1, {"fsr": [float("nan"), 0, 0, 0]}), (2, {"fsr": [float("nan"), 0, 0, 0]}),
                    (2, {"fsr": [0.0, 0, 0, 0]}), (2, {"mpu": {}}), (40, None)]:
        CLOCK.advance(dt)
        s2.force_raw(raw)
        out = s2.poll()
        forced.append({"felt": _ser(cache2), "n_stims": len(out)})
    return {"felt": felt, "stimuli": stims, "forced_felt": [f["felt"] for f in forced], "forced_n_stims": [f["n_stims"] for f in forced]}


# q7/q8 signed idle fixture (Crosstalk 12-11): -3..+2, mean below zero, nearly half below zero.
# Deterministic interleave of a fixed histogram; not the 11-15 trace, not a band.
Q7_HISTOGRAM = ((-3, 30), (-2, 120), (-1, 300), (0, 280), (1, 100), (2, 20))


def q7_idle_reads() -> List[int]:
    pools = {v: n for v, n in Q7_HISTOGRAM}
    out: List[int] = []
    while any(pools.values()):
        for v, _ in Q7_HISTOGRAM:
            if pools[v]:
                out.append(v)
                pools[v] -= 1
    return out


def run_resting_q8() -> Dict[str, Any]:
    """The q7 fixture, a press, release, and a flat stretch, through the real reader into the seat."""
    from reflexkernel.abstraction.hardware import FakeAIN0Bus, HardwareSensorReader
    from reflexkernel.perception.hardware_sensor import HardwareSensor

    bus = FakeAIN0Bus(0)
    bus.config_word = 0x42A3  # set as an attribute so the base tree runs the same fixture
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    cache: List[Any] = []
    s = HardwareSensor({"fail_open": True, "afterglow_tau_s": 35.0})
    s.bind_feel_cache(lambda sens: cache.clear() or cache.extend(sens))
    s.bind_backend(rd)
    s.start()
    seq = q7_idle_reads()[:120] + [25780, 25780, 0, -2, -3] + [-1] * 10 + q7_idle_reads()[120:200]
    felt = []
    for v in seq:
        CLOCK.advance(0.004)  # 250 SPS
        bus.ain0 = v
        s.poll()
        felt.append(_ser(cache))
    return {"felt": felt, "n": len(seq)}


class ScriptedBus:
    """Chip-level bus under HardwareSensorReader (real read_all path, incl. adc_to_unit)."""

    def __init__(self) -> None:
        self.mode: Any = 0

    def read_ain0(self) -> Any:
        if self.mode == "raise":
            raise IOError("i2c nack")
        return self.mode


SADDLE_TRACE = [
    (1, 0), (1, 25780), (1, 25780), (2, 0), (3, 0),
    (1, "raise"), (2, "recover:0"), (2, "recover:12000"), (2, 0),
    (2, "nan"), (2, 0), (2, "junk"), (2, 5000), (40, "nan"), (1, 0),
]


def run_saddle_level() -> Dict[str, Any]:
    import random

    random.seed(1234)  # the virtual lane is random by design; pin it so only the seat varies
    try:
        import numpy

        numpy.random.seed(1234)
    except ImportError:
        pass
    from fastapi.testclient import TestClient

    from reflexkernel.abstraction.hardware import HardwareSensorReader
    from reflexkernel.config import ServerConfig
    from reflexkernel.interface.server import create_app
    from reflexkernel.kernel import ReflexKernel

    root = Path(os.environ["G1_RK_ROOT"])
    tmp = tempfile.mkdtemp(prefix="g1-")
    k = ReflexKernel.from_config_path(
        root / "configs" / "sim_only.yaml",
        overrides={
            "perception": {
                "enabled_sensors": ["hardware"],
                "hardware": {"enabled": True, "fail_open": True},
                "simulation": {"auto_events": False, "interactive": False},
            },
            "output": {"visualization": "none"},
            "learner": {"store_path": tmp},
        },
    )
    hs = k.perception.get("hardware")
    bus = ScriptedBus()
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    hs.bind_backend(rd)
    app = create_app(kernel=k, server_config=ServerConfig(enable_rate_limit=False))
    H = {"X-API-Key": "reflexkernel-dev"}
    felt, kernel_felt, lines = [], [], []
    with TestClient(app) as c:
        for dt, step in SADDLE_TRACE:
            CLOCK.advance(dt)
            if isinstance(step, str) and step.startswith("recover:"):
                bus.mode = int(step.split(":")[1])
                assert rd.connect(bus)  # reader drops its link on a raised read; reconnect is honest
            elif step == "raise":
                bus.mode = "raise"
            elif step == "nan":
                bus.mode = float("nan")
            elif step == "junk":
                bus.mode = "junk"
            else:
                bus.mode = step
            r = c.get("/api/v1/sensations", headers=H).json()
            felt.append([{f: x.get(f) for f in FELT_FIELDS} for x in (r.get("sensations") or [])])
            kernel_felt.append(_ser(k.get_last_sensations()))
            e = c.get("/api/v1/experience", headers=H).json()
            ap = ((e.get("experience") or {}).get("activation_pattern") or {})
            lines.append(((ap.get("meta") or {}).get("feel_line")))
    return {"sensations": felt, "kernel_sensations": kernel_felt, "feel_line": lines}


def main() -> None:
    _patch_clocks()
    result: Dict[str, Any] = {
        "sensor_tau35": run_sensor_level(35.0),
        "sensor_tau2": run_sensor_level(2.0),
        "resting_q8": run_resting_q8(),
    }
    if os.environ.get("G1_RK_ROOT"):
        result["saddle"] = run_saddle_level()
    Path(sys.argv[1]).write_text(json.dumps(result, sort_keys=True, indent=1, default=repr) + chr(10), encoding="utf-8")


if __name__ == "__main__":
    main()
