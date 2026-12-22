"""Single-command live launcher: python -m HIAgent bench --live (Saddle child + LAN bench)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RK = REPO / "EmbodI" / "ReflexKernel"
LIVE = RK / "configs" / "front_fsr_4ch_live.yaml"

from HIAgent.bench import live_launch as LL  # noqa: E402

FAKE_SMBUS = '''
import json, os
COUNTS = os.environ.get("SMOKE_COUNTS_FILE", "")
class SMBus:
    def __init__(self, bus_id):
        self.channel = 0
    def write_i2c_block_data(self, addr, reg, data):
        self.channel = (((data[0] << 8 | data[1]) >> 12) & 0x7) - 4
    def read_i2c_block_data(self, addr, reg, n):
        if reg == 0x01:
            return [0x80 | (((self.channel + 4) & 0x7) << 4), 0x83]
        counts = [-8, -8, -8, -7]
        try:
            counts = json.loads(open(COUNTS).read())
        except Exception:
            pass
        v = int(counts[self.channel]) & 0xFFFF
        return [(v >> 8) & 0xFF, v & 0xFF]
    def close(self):
        pass
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _wait(pred, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


@pytest.fixture
def fakechip(tmp_path):
    d = tmp_path / "fakechip"
    d.mkdir()
    (d / "smbus2.py").write_text(FAKE_SMBUS)
    counts = tmp_path / "counts.json"
    counts.write_text("[-8, -8, -8, -7]")
    return d, counts


def _env(fakechip=None, xai=True):
    env = dict(os.environ)
    env.pop("SADDLE_API_KEY", None)
    env.pop("REFLEXKERNEL_API_KEY", None)
    if xai:
        env["XAI_API_KEY"] = "dummy-test-key"
    if fakechip is not None:
        d, counts = fakechip
        env["PYTHONPATH"] = str(d) + os.pathsep + env.get("PYTHONPATH", "")
        env["SMOKE_COUNTS_FILE"] = str(counts)
    return env


def _launch(args, env, log):
    return subprocess.Popen(
        [sys.executable, "-m", "HIAgent", "bench", "--live", *args],
        cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )


def test_api_key_precedence_and_ephemeral():
    assert LL.resolve_api_key("flag", {"SADDLE_API_KEY": "s", "REFLEXKERNEL_API_KEY": "r"}) == "flag"
    assert LL.resolve_api_key(None, {"SADDLE_API_KEY": "s", "REFLEXKERNEL_API_KEY": "r"}) == "s"
    assert LL.resolve_api_key(None, {"REFLEXKERNEL_API_KEY": "r"}) == "r"
    a, b = LL.resolve_api_key(None, {}), LL.resolve_api_key(None, {})
    assert a != b and len(a) >= 24


def test_saddle_command_shape():
    cmd = LL.saddle_command("/py", LIVE, 8123, 5.0)
    assert cmd[:3] == ["/py", "-m", "scripts.server"]
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert cmd[cmd.index("--port") + 1] == "8123"
    assert cmd[cmd.index("--tick-hz") + 1] == "5.0"
    assert cmd[cmd.index("--config") + 1] == str(LIVE)


def test_cli_exposes_live_flag():
    p = subprocess.run([sys.executable, "-m", "HIAgent", "bench", "--help"], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0
    for flag in ("--live", "--saddle-config", "--saddle-port", "--tick-hz", "--saddle-timeout"):
        assert flag in p.stdout


def test_saddle_startup_crash_surfaces_and_exits_nonzero(tmp_path):
    log_path = tmp_path / "launch.log"
    bench_port = _free_port()
    with open(log_path, "w") as log:
        proc = _launch(["--port", str(bench_port), "--log-dir", str(tmp_path / "logs")], _env(None), log)
        rc = proc.wait(timeout=90)
    out = log_path.read_text()
    assert rc != 0
    assert "LIVE HARDWARE ERROR" in out
    assert "Saddle exited during startup" in out
    assert not _listening(bench_port)
    assert not list((tmp_path / "logs").glob("*.jsonl")) if (tmp_path / "logs").exists() else True


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_live_lifecycle_and_clean_teardown(tmp_path, fakechip, sig):
    log_path = tmp_path / "launch.log"
    logs = tmp_path / "logs"
    bench_port, saddle_port = _free_port(), _free_port()
    d, counts = fakechip
    with open(log_path, "w") as log:
        proc = _launch(
            ["--host", "127.0.0.1", "--port", str(bench_port), "--saddle-port", str(saddle_port),
             "--tick-hz", "5", "--log-dir", str(logs)],
            _env(fakechip), log,
        )
        try:
            assert _wait(lambda: "Bench ready" in log_path.read_text(), 60), log_path.read_text()
            out = log_path.read_text()
            assert "Live ADS1115 bound through AfferentBus" in out
            assert "background_tick_hz=5.0 background_tick_alive=True" in out
            assert _listening(bench_port) and _listening(saddle_port)
            # let the 5 Hz ticker + 4.5 Hz bench poll run, with a press partway
            time.sleep(1.5)
            counts.write_text("[23234, -8, -8, -7]")
            time.sleep(2.0)
            proc.send_signal(sig)
            rc = proc.wait(timeout=40)
        finally:
            if proc.poll() is None:
                proc.kill()
    out = log_path.read_text()
    assert rc == 0, out
    jsonls = list(logs.glob("bench_*.jsonl"))
    assert len(jsonls) == 1
    rows = [json.loads(line) for line in jsonls[0].read_text().splitlines() if line.strip()]
    assert rows[-1]["t"] == "session_end"
    samples = [r for r in rows if r["t"] == "signal_sample"]
    assert any(s.get("state") == "PRESENT" for r in samples for s in r.get("seats", []))
    md = jsonls[0].with_suffix(".md")
    assert md.is_file() and "digest" in md.read_text().lower()
    assert "Saddle pid" in out and "exited" in out
    assert _wait(lambda: not _listening(bench_port) and not _listening(saddle_port), 5)
    kids = subprocess.run(["pgrep", "-f", "scripts.server --config " + str(LIVE)], capture_output=True, text=True)
    assert kids.stdout.strip() == "", kids.stdout


def test_unexpected_saddle_death_stops_bench(tmp_path, fakechip):
    log_path = tmp_path / "launch.log"
    logs = tmp_path / "logs"
    bench_port, saddle_port = _free_port(), _free_port()
    with open(log_path, "w") as log:
        proc = _launch(
            ["--host", "127.0.0.1", "--port", str(bench_port), "--saddle-port", str(saddle_port),
             "--log-dir", str(logs)],
            _env(fakechip), log,
        )
        try:
            assert _wait(lambda: "Bench ready" in log_path.read_text(), 60), log_path.read_text()
            line = [ln for ln in log_path.read_text().splitlines() if ln.startswith("[launch] Saddle pid")][0]
            saddle_pid = int(line.split()[3])
            os.kill(saddle_pid, signal.SIGKILL)
            rc = proc.wait(timeout=40)
        finally:
            if proc.poll() is None:
                proc.kill()
    out = log_path.read_text()
    assert rc == 1, out
    assert "Saddle exited unexpectedly" in out
    rows = [json.loads(ln) for ln in next(logs.glob("bench_*.jsonl")).read_text().splitlines() if ln.strip()]
    assert rows[-1]["t"] == "session_end"
    assert _wait(lambda: not _listening(bench_port), 5)
