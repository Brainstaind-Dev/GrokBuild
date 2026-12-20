"""Awake-and-awaiting boot unit: the 14 fixture cases from the 2026-10-07 brief §6.

Search names: awake-and-awaiting, embodi-awake, boot_health, boot trail.

All fakes: fake I2C node path (a plain file under tmp), fake network, fake
services (fake systemctl), fake clock, fake systemd for enable/boot. No Pi,
no real device, no real network, no real systemctl, no git.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PI_DIR = REPO_ROOT / "scripts" / "pi"
SCRIPT = PI_DIR / "embodi_awake.py"
UNIT = PI_DIR / "systemd" / "embodi-awake.service"
PING_UNIT = PI_DIR / "systemd" / "embodi-awake-ping.service"

_spec = importlib.util.spec_from_file_location("embodi_awake", SCRIPT)
awake = importlib.util.module_from_spec(_spec)
sys.modules["embodi_awake"] = awake
_spec.loader.exec_module(awake)

SHA = "0123456789abcdef0123456789abcdef01234567"
# 2026-10-07T23:20:00Z == 18:20 CDT (the brief's Dream-live hour)
WALL_NOW = 1791415200.0
UPTIME = 42.0
FORBIDDEN_SAMPLE_KEYS = ("feel_line", "activation_pattern", "afterglow", "sample", "silence", "stimulus")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, wall: float = WALL_NOW, mono: float = UPTIME, step_wall_on_first_sleep: float = 0.0):
        self.wall = wall
        self.mono = mono
        self._step = step_wall_on_first_sleep
        self.sleeps: list[float] = []

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.mono += s
        self.wall += s
        if self._step:
            self.wall += self._step  # NTP-style wall step, monotonic unaffected
            self._step = 0.0


class FakeNetwork:
    def __init__(self, up: bool = True, status: int = 200):
        self.up = up
        self.status = status
        self.calls: list[tuple[str, bytes, float]] = []

    def post(self, url: str, body: bytes, timeout: float) -> int:
        self.calls.append((url, body, timeout))
        if not self.up:
            raise OSError("fake network: unreachable")
        return self.status


class FakeServices:
    """Fake systemctl. Anything that is not `systemctl start|stop <unit>` explodes."""

    def __init__(self, failing: tuple[str, ...] = ()):
        self.failing = set(failing)
        self.active: set[str] = set()
        self.calls: list[list[str]] = []

    def run(self, argv) -> int:
        argv = list(argv)
        self.calls.append(argv)
        assert argv[0] == "systemctl" and argv[1] in ("start", "stop") and len(argv) == 3, argv
        verb, name = argv[1], argv[2]
        if verb == "start":
            if name in self.failing:
                return 1
            self.active.add(name)
            return 0
        self.active.discard(name)
        return 0


class FakeHost:
    def __init__(self, clock=None, network=None, services=None, appear: dict | None = None):
        self.clock = clock or FakeClock()
        self.network = network or FakeNetwork()
        self.services = services or FakeServices()
        self.appear = dict(appear or {})  # node path -> monotonic time it shows up
        self.exists_calls: list[str] = []

    def wall_utc(self) -> float:
        return self.clock.wall

    def monotonic(self) -> float:
        return self.clock.mono

    def sleep(self, s: float) -> None:
        self.clock.sleep(s)
        for path, t in list(self.appear.items()):
            if self.clock.mono >= t:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"")
                del self.appear[path]

    def uptime_s(self) -> float:
        return self.clock.mono

    def exists(self, path: str) -> bool:
        self.exists_calls.append(path)
        return Path(path).exists()

    def run(self, argv) -> int:
        return self.services.run(argv)

    def post_json(self, url: str, body: bytes, timeout: float) -> int:
        return self.network.post(url, body, timeout)


@pytest.fixture
def world(tmp_path):
    """Fake Pi: fake /dev/i2c-1, fake repo with .git + a map, fake /var/lib trail path."""
    node = tmp_path / "dev" / "i2c-1"
    node.parent.mkdir(parents=True)
    node.write_bytes(b"")
    repo = tmp_path / "home" / "roguequark" / "GrokBuild"
    (repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (repo / ".git" / "refs" / "heads" / "master").write_text(SHA + "\n", encoding="utf-8")
    cfg_dir = repo / "EmbodI" / "ReflexKernel" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "afferent_map.yaml").write_text("zones: {}\n", encoding="utf-8")
    trail = tmp_path / "var" / "lib" / "embodi" / "awake" / "boot_trail.jsonl"
    env = {
        "EMBODI_AWAKE_TRAIL": str(trail),
        "EMBODI_AWAKE_I2C_NODES": str(node),
        "EMBODI_AWAKE_I2C_WAIT_S": "30",
        "EMBODI_AWAKE_I2C_POLL_S": "1",
        "EMBODI_AWAKE_REPO": str(repo),
    }
    return {"root": tmp_path, "node": node, "repo": repo, "trail": trail, "env": env}


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def lines(trail: Path) -> list[dict]:
    return [json.loads(x) for x in trail.read_text(encoding="utf-8").splitlines() if x.strip()]


def boot(world, host, **extra) -> int:
    return awake.main(["boot"], env={**world["env"], **extra}, host=host)


def ping(world, host, **extra) -> int:
    return awake.main(["ping"], env={**world["env"], **extra}, host=host)


def parse_unit(path: Path) -> dict[str, list[tuple[str, str]]]:
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        key, _, value = line.partition("=")
        sections[current].append((key.strip(), value.strip()))
    return sections


def unit_values(sections, section: str, key: str) -> list[str]:
    return [v for k, v in sections.get(section, []) if k == key]


class FakeSystemd:
    """Just enough systemd: install = copy file, enable = WantedBy symlink marker, boot = run wanted units."""

    def __init__(self, root: Path, world, host):
        self.unit_dir = root / "etc" / "systemd" / "system"
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        self.world = world
        self.host = host
        self.loaded: set[str] = set()
        self.active: set[str] = set()
        self.ran: list[str] = []

    def install(self, src: Path) -> None:
        shutil.copy2(src, self.unit_dir / src.name)

    def daemon_reload(self) -> None:
        self.loaded = {p.name for p in self.unit_dir.glob("*.service")}

    def _wants(self, name: str) -> list[Path]:
        sections = parse_unit(self.unit_dir / name)
        return [self.unit_dir / f"{t}.wants" / name for t in unit_values(sections, "Install", "WantedBy")]

    def enable(self, name: str) -> None:
        for link in self._wants(name):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_text(str(self.unit_dir / name), encoding="utf-8")

    def is_enabled(self, name: str) -> bool:
        return any(p.name == name for p in self.unit_dir.glob("*.wants/*"))

    def disable_now(self, name: str) -> None:
        for link in self.unit_dir.glob(f"*.wants/{name}"):
            link.unlink()
        if name in self.active:
            self.active.discard(name)
            for svc in list(self.host.services.active):  # stopping the body
                self.host.services.run(["systemctl", "stop", svc])

    def boot(self) -> str:
        self.active = set()
        self.host.services.active = set()  # reboot: nothing survives
        self.host.clock.mono = UPTIME
        wanted = sorted({p.name for p in self.unit_dir.glob("multi-user.target.wants/*")})
        wanted.sort(key=lambda n: n != "embodi-awake.service")  # After= ordering
        for name in wanted:
            exec_start = unit_values(parse_unit(self.unit_dir / name), "Service", "ExecStart")[0]
            assert exec_start.split()[1].endswith("scripts/pi/embodi_awake.py")
            self.ran.append(name)
            rc = awake.main([exec_start.split()[-1]], env=self.world["env"], host=self.host)
            if rc == 0:
                self.active.add(name)
        return self.body_state()

    def body_state(self) -> str:
        return "awake-awaiting" if "embodi-awake.service" in self.active else awake.BODY_STACK_OFF


# ---------------------------------------------------------------------------
# §6 fixture matrix
# ---------------------------------------------------------------------------


def test_01_happy_path(world):
    host = FakeHost()
    rc = boot(world, host, EMBODI_AWAKE_SERVICES="embodi-afferent.service")
    assert rc == 0
    recs = lines(world["trail"])
    assert len(recs) == 1
    assert list(recs[0].keys()) == list(awake.HEALTH_FIELDS)
    assert recs[0] == {
        "kind": "boot_health",
        "lane": "diagnostics",
        "state": "awake-awaiting",
        "boot_utc": "2026-10-07T23:19:18Z",
        "boot_ct": "2026-10-07T18:19:18-05:00 CDT",
        "uptime_s": 42,
        "head": SHA,
        "saddle": "off",
        "hi": "off",
        "feel_tap": "off",
        "binds": 0,
        "i2c_nodes": [str(world["node"])],
        "ack": "unprobed",
        "probe": "never",
        "unit_result": "ok",
    }
    assert host.services.active == {"embodi-afferent.service"}
    assert host.network.calls == []


def test_02_missing_i2c_node_after_bounded_wait(world):
    world["node"].unlink()
    host = FakeHost()
    start = host.clock.mono
    rc = boot(world, host, EMBODI_AWAKE_SERVICES="embodi-afferent.service")
    assert rc == 1
    waited = host.clock.mono - start
    assert 30.0 <= waited <= 31.0  # bounded, not forever, not a retry storm
    assert set(host.exists_calls) == {str(world["node"])}  # presence only
    rec = lines(world["trail"])[-1]
    assert rec["state"] == "fail"
    assert rec["unit_result"] == "fail:i2c_node"
    assert rec["ack"] == "unprobed" and rec["probe"] == "never"
    assert rec["i2c_nodes"] == []
    assert host.services.calls == []  # stop: nothing started

    # A node that shows up inside the wait is fine.
    world["trail"].unlink()
    host2 = FakeHost(appear={str(world["node"]): UPTIME + 5})
    assert boot(world, host2) == 0
    assert lines(world["trail"])[-1]["unit_result"] == "ok"


def test_03_no_network_i2c_present_body_stays_awake(world):
    host = FakeHost(network=FakeNetwork(up=False))
    rc = boot(world, host, EMBODI_AWAKE_SERVICES="embodi-afferent.service")
    assert rc == 0
    assert host.network.calls == []  # network is not in the start path
    health_bytes = world["trail"].read_bytes()
    assert lines(world["trail"])[0]["state"] == "awake-awaiting"

    calls_before = list(host.services.calls)
    prc = ping(world, host, EMBODI_AWAKE_PING="on", EMBODI_AWAKE_PING_URL="https://sink.invalid/hook")
    assert prc == 0
    assert len(host.network.calls) == 1
    assert host.services.calls == calls_before  # ping never stops/restarts the body
    assert host.services.active == {"embodi-afferent.service"}
    recs = lines(world["trail"])
    assert len(recs) == 2
    assert world["trail"].read_bytes().startswith(health_bytes)  # boot_health untouched
    assert recs[1] == {
        "kind": "boot_ping",
        "lane": "diagnostics",
        "boot_utc": recs[0]["boot_utc"],
        "ping": "fail",
        "sink": "webhook",
    }


def test_04_mid_start_service_fail_stops_no_restart(world):
    services = FakeServices(failing=("embodi-listen.service",))
    host = FakeHost(services=services)
    rc = boot(world, host, EMBODI_AWAKE_SERVICES="embodi-afferent.service embodi-listen.service embodi-third.service")
    assert rc == 1
    assert services.calls == [
        ["systemctl", "start", "embodi-afferent.service"],
        ["systemctl", "start", "embodi-listen.service"],
        ["systemctl", "stop", "embodi-afferent.service"],
    ]  # one start each, no retry, nothing after the failure, started ones stopped
    assert services.active == set()
    rec = lines(world["trail"])[-1]
    assert rec["state"] == "fail"
    assert rec["unit_result"] == "fail:service:embodi-listen.service"
    assert unit_values(parse_unit(UNIT), "Service", "Restart") == ["no"]


def test_05_trail_write_fail_stops(world, capsys):
    world["trail"].mkdir(parents=True)  # trail path is a directory: append must fail
    host = FakeHost()
    rc = boot(world, host, EMBODI_AWAKE_SERVICES="embodi-afferent.service")
    assert rc == 1
    assert "fail:write_note" in capsys.readouterr().err
    assert host.services.active == set()
    assert host.services.calls[-1] == ["systemctl", "stop", "embodi-afferent.service"]

    # A trail inside the git working tree is refused the same way (it would dirty the clone).
    inside = world["repo"] / "boot_trail.jsonl"
    host2 = FakeHost()
    assert boot(world, host2, EMBODI_AWAKE_TRAIL=str(inside)) == 1
    assert not inside.exists()
    assert "fail:write_note" in capsys.readouterr().err


def test_06_off_switch_next_boot_body_off(world):
    host = FakeHost()
    world["env"]["EMBODI_AWAKE_SERVICES"] = "embodi-afferent.service"
    sd = FakeSystemd(world["root"], world, host)
    sd.install(UNIT)
    sd.daemon_reload()
    sd.enable("embodi-awake.service")  # Tender's separate step, on Bob's word
    assert sd.boot() == "awake-awaiting"
    assert len(lines(world["trail"])) == 1

    sd.disable_now("embodi-awake.service")  # off switch
    assert not sd.is_enabled("embodi-awake.service")
    assert host.services.active == set()
    assert sd.body_state() == awake.BODY_STACK_OFF

    host.services.calls.clear()
    assert sd.boot() == awake.BODY_STACK_OFF  # next boot: body off
    assert host.services.calls == []
    assert len(lines(world["trail"])) == 1  # no note: the unit did not run


def test_07_feel_tap_flag_off_no_samples(world):
    before = snapshot(world["root"])
    host = FakeHost()
    assert boot(world, host) == 0
    after = snapshot(world["root"])
    changed = {k for k in after if before.get(k) != after[k]}
    trail_rel = str(world["trail"].relative_to(world["root"]))
    assert changed == {trail_rel}  # nothing but the one note was written anywhere
    rec = lines(world["trail"])[0]
    assert rec["feel_tap"] == "off" and rec["saddle"] == "off" and rec["hi"] == "off"
    text = world["trail"].read_text(encoding="utf-8").lower()
    for key in FORBIDDEN_SAMPLE_KEYS:
        assert key not in text

    # The flag is real: the unit refuses to start the feel tap, Saddle or HI.
    for name in ("embodi-feel-tap.service", "saddle.service", "embodi-hi.service", "hiagent.service"):
        h = FakeHost()
        assert boot(world, h, EMBODI_AWAKE_SERVICES=name) == 1
        assert h.services.calls == []
        assert lines(world["trail"])[-1]["unit_result"] == f"fail:service:{name}"

    # The script never pulls in the feel path (no ReflexKernel / Feel-Mind imports).
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not mods & {"reflexkernel", "SensoryCortex", "HIAgent"}


def test_08_second_boot_appends(world):
    assert boot(world, FakeHost()) == 0
    first = world["trail"].read_bytes()
    later = FakeHost(clock=FakeClock(wall=WALL_NOW + 86400, mono=UPTIME))
    assert boot(world, later) == 0
    data = world["trail"].read_bytes()
    assert data.startswith(first)  # prior line still present, byte for byte
    recs = lines(world["trail"])
    assert len(recs) == 2
    assert recs[0]["boot_utc"] == "2026-10-07T23:19:18Z"
    assert recs[1]["boot_utc"] == "2026-10-08T23:19:18Z"


def test_09_witness_line_carries_local_head(world, tmp_path):
    host = FakeHost()
    assert boot(world, host) == 0
    assert lines(world["trail"])[0]["head"] == SHA
    assert all(c[0] == "systemctl" for c in host.services.calls)  # no git

    git = world["repo"] / ".git"
    # packed ref
    (git / "refs" / "heads" / "master").unlink()
    (git / "packed-refs").write_text(f"# pack-refs with: peeled\n{SHA} refs/heads/master\n", encoding="utf-8")
    assert awake.read_local_head(str(world["repo"])) == SHA
    # detached HEAD
    other = "f" * 40
    (git / "HEAD").write_text(other + "\n", encoding="utf-8")
    assert awake.read_local_head(str(world["repo"])) == other
    # worktree-style .git file with commondir
    wt = tmp_path / "wt"
    wtgit = git / "worktrees" / "wt"
    wtgit.mkdir(parents=True)
    (wtgit / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (wtgit / "commondir").write_text("../..\n", encoding="utf-8")
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wtgit}\n", encoding="utf-8")
    assert awake.read_local_head(str(wt)) == SHA
    # no repo -> honest "unknown", not a fail
    assert awake.read_local_head(str(tmp_path / "nowhere")) == "unknown"


def test_10_clock_skew_one_hour_not_a_fail(world, monkeypatch):
    for step in (+3600.0, -3600.0):
        if world["trail"].exists():
            world["trail"].unlink()
        world["node"].unlink(missing_ok=True)
        # Wall clock steps ±1 h during the I2C wait (NTP / RTC-less Pi); node appears at +5 s.
        clock = FakeClock(step_wall_on_first_sleep=step)
        host = FakeHost(clock=clock, appear={str(world["node"]): UPTIME + 5})
        monkeypatch.setenv("TZ", "America/New_York")  # wrong host zone must not leak in
        assert boot(world, host) == 0  # skew is not a fail; wait is monotonic
        rec = lines(world["trail"])[0]
        assert rec["state"] == "awake-awaiting" and rec["unit_result"] == "ok"
        expected = awake.format_times(clock.wall - clock.mono)
        assert rec["boot_utc"] == expected["boot_utc"] and rec["boot_utc"].endswith("Z")
        assert rec["boot_ct"] == expected["boot_ct"]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d-0[56]:00 C[DS]T", rec["boot_ct"])
    # boot_ct label follows US Central rules from UTC alone.
    assert awake.format_times(1791415158.0) == {
        "boot_utc": "2026-10-07T23:19:18Z",
        "boot_ct": "2026-10-07T18:19:18-05:00 CDT",
    }
    assert awake.format_times(1768500000.0)["boot_ct"].endswith("-06:00 CST")  # 2026-01-15
    assert awake.format_times(1793516400.0 - 1)["boot_ct"].endswith("CDT")  # just before fall-back
    assert awake.format_times(1793516400.0)["boot_ct"].endswith("CST")  # 2026-11-01 07:00Z


def test_11_ping_default_off_no_outbound(world):
    host = FakeHost()
    assert boot(world, host) == 0
    assert ping(world, host) == 0
    # A URL alone does not turn the ping on.
    assert ping(world, host, EMBODI_AWAKE_PING_URL="https://sink.invalid/hook") == 0
    assert host.network.calls == []
    assert [r["kind"] for r in lines(world["trail"])] == ["boot_health"]
    for unit in (UNIT, PING_UNIT):
        assert "EMBODI_AWAKE_PING=off" in unit_values(parse_unit(unit), "Service", "Environment")
    assert awake.Config.from_env({}).ping is False


def test_12_ping_enabled_payload_health_fields_only(world):
    host = FakeHost()
    secrets = {
        "XAI_API_KEY": "xai-supersecret-token",
        "GITHUB_TOKEN": "ghp_supersecret",
        "EMBODI_AWAKE_PING": "on",
        "EMBODI_AWAKE_PING_URL": "https://sink.invalid/hook?key=urlsecret",
        "EMBODI_AWAKE_PING_SINK": "bob-webhook",
    }
    assert boot(world, host, **secrets) == 0
    assert ping(world, host, **secrets) == 0
    assert len(host.network.calls) == 1
    url, body, _timeout = host.network.calls[0]
    payload = json.loads(body)
    assert list(payload.keys()) == list(awake.PING_PAYLOAD_FIELDS)
    health = lines(world["trail"])[0]
    assert all(payload[k] == health[k] for k in payload)
    text = body.decode("utf-8").lower()
    for bad in ("xai", "secret", "token", "ghp_", "env", "git", "head", SHA, "map", "feel",
                "stimulus", "ack", "unprobed", "probe", "saddle", '"hi"'):
        assert bad not in text, bad
    ping_line = lines(world["trail"])[1]
    assert ping_line == {
        "kind": "boot_ping",
        "lane": "diagnostics",
        "boot_utc": health["boot_utc"],
        "ping": "ok",
        "sink": "bob-webhook",
    }
    assert "urlsecret" not in world["trail"].read_text(encoding="utf-8")  # sink label only


def test_13_hard_reject_guards(world, monkeypatch):
    body = parse_unit(UNIT)
    ping_u = parse_unit(PING_UNIT)
    for sections in (body, ping_u):
        assert unit_values(sections, "Service", "Restart") == ["no"]
        assert unit_values(sections, "Service", "Type") == ["oneshot"]
        keys = {k for sec in sections.values() for k, _ in sec}
        assert not keys & {"WatchdogSec", "StartLimitBurst", "StartLimitIntervalSec", "RestartSec"}
        for key in ("After", "Wants", "Requires", "BindsTo", "Requisite"):
            for value in unit_values(sections, "Unit", key):
                assert "network" not in value, (key, value)
        for _sec, items in sections.items():
            for k, v in items:
                assert "network-online" not in v
                if k.startswith("Exec"):
                    assert not re.search(r"\bgit\b|i2c(detect|get|set|transfer)", v)
    assert unit_values(body, "Service", "RestrictAddressFamilies") == ["AF_UNIX"]  # cannot bind IP
    for key in ("Requires", "BindsTo", "PartOf", "Conflicts", "PropagatesReloadTo", "Requisite"):
        assert unit_values(ping_u, "Unit", key) == []  # ping cannot stop/restart the body

    # Static: no git, no I2C bus access, no map write, no sockets in the script.
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    consts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert "git" not in consts
    for bad in ("i2cdetect", "i2cget", "i2cset", "i2ctransfer", "smbus", "ioctl", "afferent_map", "mind_map"):
        assert not any(bad in c for c in consts), bad
    mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not mods & {"smbus", "smbus2", "fcntl", "socket", "socketserver", "http.server"}

    # Real host seam refuses anything but systemctl start/stop (so: no git, no enable).
    real = awake.RealHost()
    for argv in (["git", "rev-parse", "HEAD"], ["git", "fetch"], ["i2cdetect", "-y", "1"],
                 ["systemctl", "enable", "embodi-awake.service"]):
        with pytest.raises(PermissionError):
            real.run(argv)

    # Runtime: no subprocess, no socket bind, no map write, only the trail changes.
    def boom(*a, **k):
        raise AssertionError("forbidden call during boot")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(socket.socket, "bind", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    before = snapshot(world["root"])
    host = FakeHost()
    assert boot(world, host, EMBODI_AWAKE_SERVICES="embodi-afferent.service") == 0
    after = snapshot(world["root"])
    assert {k for k in after if before.get(k) != after[k]} == {str(world["trail"].relative_to(world["root"]))}
    assert all(c[0] == "systemctl" and c[1] in ("start", "stop") for c in host.services.calls)
    rec = lines(world["trail"])[0]
    assert rec["binds"] == 0 and rec["ack"] == "unprobed" and rec["probe"] == "never"


def test_14_pull_is_not_enable(world):
    host = FakeHost()
    sd = FakeSystemd(world["root"], world, host)

    # "Pull": the new files land in the clone. Nothing reaches systemd.
    clone_pi = world["repo"] / "scripts" / "pi"
    shutil.copytree(PI_DIR / "systemd", clone_pi / "systemd")
    shutil.copy2(SCRIPT, clone_pi / SCRIPT.name)
    sd.daemon_reload()
    assert sd.loaded == set()
    assert sd.boot() == awake.BODY_STACK_OFF

    # "Install" (copy + daemon-reload) still does not enable or start.
    sd.install(UNIT)
    sd.install(PING_UNIT)
    sd.daemon_reload()
    assert sd.loaded == {"embodi-awake.service", "embodi-awake-ping.service"}
    assert not sd.is_enabled("embodi-awake.service")
    assert not sd.is_enabled("embodi-awake-ping.service")
    assert sd.active == set()
    assert sd.boot() == awake.BODY_STACK_OFF
    assert sd.ran == [] and host.services.calls == []
    assert not world["trail"].exists()

    # No install hook anywhere in the repo's Pi path enables or starts the unit.
    hook_names = {"post-merge", "post-checkout", "post-rewrite", "post-update"}
    assert not (REPO_ROOT / ".githooks").exists()
    assert not any(p.name in hook_names for p in (REPO_ROOT / "scripts").rglob("*"))
    pattern = re.compile(r"systemctl\s+(?:--\S+\s+)*(?:enable|start|reenable|link)\b[^\n]*embodi-awake")
    for f in list(PI_DIR.glob("*.sh")) + [SCRIPT]:
        assert not pattern.search(f.read_text(encoding="utf-8")), f
