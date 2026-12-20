#!/usr/bin/env python3
"""Embodi awake-and-awaiting boot note (diagnostics lane).

Search names: awake-and-awaiting, embodi-awake, boot_health, boot trail.

Brief: Crosstalk papers/2026-10-07-madwizard-awake-and-awaiting-workshop-brief.md
(builds on papers/2026-10-06-madwizard-awake-and-awaiting-lattice-s6-lock.md).

Two subcommands, each run by its own systemd oneshot (see scripts/pi/systemd/):

``boot`` (embodi-awake.service)
    1. Bounded wait for I2C node *presence* (a file check, never a bus
       transaction; no address probe).
    2. Start the configured body services in order (default: none). Saddle,
       HI and the feel tap are refused by name and always recorded ``off``.
    3. Append exactly one ``boot_health`` JSON line to the trail.
    Any fail (``fail:i2c_node``, ``fail:service:<name>``, ``fail:write_note``)
    stops services this run started and exits 1. No retry, no watchdog,
    no self-heal. Network is not part of the start path.

``ping`` (embodi-awake-ping.service, a separate later oneshot)
    Off by default (no outbound call at all). When enabled, posts a
    health-fields-only payload to the sink Bob names and appends its own
    ``boot_ping`` line. It never stops, restarts or edits the body unit,
    never touches ``boot_health``, and always exits 0.

Hard lines held by this file: no git (``head`` is read from ``.git`` files,
local only, no fetch), no I2C probe, no map write, no bind (no sockets in the
body path), no feel_line / activation_pattern / afterglow / silence sample.
The trail is append-only JSON Lines, outside the git working tree.

Standard library only, so it runs under the system ``python3`` without the
ReflexKernel venv and never imports ReflexKernel / Feel-Mind / Stimulus code.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence

UNIT_NAME = "embodi-awake.service"
PING_UNIT_NAME = "embodi-awake-ping.service"

DEFAULT_TRAIL = "/var/lib/embodi/awake/boot_trail.jsonl"
DEFAULT_I2C_NODES = ("/dev/i2c-1",)
DEFAULT_I2C_WAIT_S = 30.0
DEFAULT_I2C_POLL_S = 1.0
DEFAULT_PING_TIMEOUT_S = 10.0
DEFAULT_PING_SINK = "webhook"
PROC_UPTIME = "/proc/uptime"

KIND_HEALTH = "boot_health"
KIND_PING = "boot_ping"
LANE = "diagnostics"
STATE_AWAKE = "awake-awaiting"
STATE_FAIL = "fail"
BODY_STACK_OFF = "BODY_STACK_OFF"

# Field order of the boot_health record (brief §2).
HEALTH_FIELDS = (
    "kind",
    "lane",
    "state",
    "boot_utc",
    "boot_ct",
    "uptime_s",
    "head",
    "saddle",
    "hi",
    "feel_tap",
    "binds",
    "i2c_nodes",
    "ack",
    "probe",
    "unit_result",
)

# Ping payload whitelist: health fields minus anything that is git (head),
# ACK (ack/probe) or Saddle / HI / feel text (lattice §4 "never carry ...").
PING_PAYLOAD_FIELDS = (
    "kind",
    "lane",
    "state",
    "boot_utc",
    "boot_ct",
    "uptime_s",
    "binds",
    "i2c_nodes",
    "unit_result",
)

# Services the awake unit must never start: Saddle, HI(Agent), feel tap.
_REFUSED_SERVICE = re.compile(r"(saddle|hiagent|hi[-_]?agent|feel|(^|[-_.@])hi([-_.@]|$))", re.I)
_VALID_UNIT = re.compile(r"^[A-Za-z0-9@._:-]+$")
_TRUE = {"1", "on", "true", "yes", "enabled"}


# ---------------------------------------------------------------------------
# Host seam (real on the Pi; fakes in tests)
# ---------------------------------------------------------------------------


class RealHost:
    """Thin host seam. The only subprocess it will ever run is systemctl start/stop."""

    def wall_utc(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def uptime_s(self) -> float:
        try:
            with open(PROC_UPTIME, "r", encoding="ascii") as fh:
                return float(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            return time.monotonic()

    def exists(self, path: str) -> bool:
        # Presence only: stat the node, never open it, never ioctl it.
        return os.path.exists(path)

    def run(self, argv: Sequence[str]) -> int:
        if len(argv) != 3 or argv[0] != "systemctl" or argv[1] not in ("start", "stop"):
            raise PermissionError(f"embodi-awake refuses to run {list(argv)!r}")
        try:
            return subprocess.run(list(argv), check=False, timeout=90).returncode
        except (OSError, subprocess.SubprocessError):
            return 1

    def post_json(self, url: str, body: bytes, timeout: float) -> int:
        import urllib.request  # imported lazily: the boot path never loads it

        req = urllib.request.Request(
            url, data=body, method="POST", headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (Bob-named sink)
            return int(resp.status)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _default_repo() -> str:
    # scripts/pi/embodi_awake.py -> repo root
    return str(Path(__file__).resolve().parents[2])


def _split(value: str) -> List[str]:
    return [p for p in re.split(r"[\s,]+", value.strip()) if p]


@dataclass
class Config:
    trail: str = DEFAULT_TRAIL
    i2c_nodes: List[str] = field(default_factory=lambda: list(DEFAULT_I2C_NODES))
    i2c_wait_s: float = DEFAULT_I2C_WAIT_S
    i2c_poll_s: float = DEFAULT_I2C_POLL_S
    services: List[str] = field(default_factory=list)
    repo: str = field(default_factory=_default_repo)
    ping: bool = False
    ping_url: str = ""
    ping_sink: str = DEFAULT_PING_SINK
    ping_timeout_s: float = DEFAULT_PING_TIMEOUT_S

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Config":
        cfg = cls()
        if env.get("EMBODI_AWAKE_TRAIL"):
            cfg.trail = env["EMBODI_AWAKE_TRAIL"]
        if env.get("EMBODI_AWAKE_I2C_NODES"):
            cfg.i2c_nodes = _split(env["EMBODI_AWAKE_I2C_NODES"])
        if env.get("EMBODI_AWAKE_I2C_WAIT_S"):
            cfg.i2c_wait_s = max(0.0, float(env["EMBODI_AWAKE_I2C_WAIT_S"]))
        if env.get("EMBODI_AWAKE_I2C_POLL_S"):
            cfg.i2c_poll_s = max(0.05, float(env["EMBODI_AWAKE_I2C_POLL_S"]))
        if env.get("EMBODI_AWAKE_SERVICES"):
            cfg.services = _split(env["EMBODI_AWAKE_SERVICES"])
        if env.get("EMBODI_AWAKE_REPO"):
            cfg.repo = env["EMBODI_AWAKE_REPO"]
        cfg.ping = env.get("EMBODI_AWAKE_PING", "off").strip().lower() in _TRUE
        cfg.ping_url = env.get("EMBODI_AWAKE_PING_URL", "").strip()
        if env.get("EMBODI_AWAKE_PING_SINK"):
            cfg.ping_sink = env["EMBODI_AWAKE_PING_SINK"].strip()
        if env.get("EMBODI_AWAKE_PING_TIMEOUT_S"):
            cfg.ping_timeout_s = max(0.5, float(env["EMBODI_AWAKE_PING_TIMEOUT_S"]))
        return cfg


# ---------------------------------------------------------------------------
# Time: boot_utc authoritative, boot_ct labelled companion
# ---------------------------------------------------------------------------


def _nth_sunday(year: int, month: int, n: int) -> _dt.date:
    d = _dt.date(year, month, 1)
    d += _dt.timedelta(days=(6 - d.weekday()) % 7)
    return d + _dt.timedelta(weeks=n - 1)


def ct_offset_hours(utc: _dt.datetime) -> int:
    """US Central offset from UTC rules alone (never the host's local zone)."""
    y = utc.year
    start = _dt.datetime.combine(_nth_sunday(y, 3, 2), _dt.time(8, 0), _dt.timezone.utc)
    end = _dt.datetime.combine(_nth_sunday(y, 11, 1), _dt.time(7, 0), _dt.timezone.utc)
    return -5 if start <= utc < end else -6


def format_times(boot_epoch: float) -> Dict[str, str]:
    utc = _dt.datetime.fromtimestamp(int(round(boot_epoch)), tz=_dt.timezone.utc)
    off = ct_offset_hours(utc)
    ct = utc.astimezone(_dt.timezone(_dt.timedelta(hours=off)))
    label = "CDT" if off == -5 else "CST"
    return {
        "boot_utc": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "boot_ct": ct.isoformat() + " " + label,
    }


# ---------------------------------------------------------------------------
# Witness: local HEAD from .git files only (no git, no fetch)
# ---------------------------------------------------------------------------

_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def read_local_head(repo: str) -> str:
    try:
        git = Path(repo) / ".git"
        if git.is_file():  # worktree / submodule: "gitdir: <path>"
            text = git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return "unknown"
            gitdir = Path(text[len("gitdir:"):].strip())
            if not gitdir.is_absolute():
                gitdir = (Path(repo) / gitdir).resolve()
        else:
            gitdir = git
        commondir = gitdir
        cd_file = gitdir / "commondir"
        if cd_file.is_file():
            commondir = (gitdir / cd_file.read_text(encoding="utf-8").strip()).resolve()
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
        if _SHA.match(head):
            return head
        if not head.startswith("ref:"):
            return "unknown"
        ref = head[len("ref:"):].strip()
        for base in (gitdir, commondir):
            ref_file = base / ref
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8").strip()
                return sha if _SHA.match(sha) else "unknown"
        packed = commondir / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split(" ", 1)
                if len(parts) == 2 and parts[1] == ref and _SHA.match(parts[0]):
                    return parts[0]
    except OSError:
        pass
    return "unknown"


# ---------------------------------------------------------------------------
# Trail: append-only JSON Lines, outside the git working tree
# ---------------------------------------------------------------------------


def _inside(child: str, parent: str) -> bool:
    try:
        c = os.path.normcase(os.path.realpath(child))
        p = os.path.normcase(os.path.realpath(parent))
        return os.path.commonpath([c, p]) == p
    except ValueError:  # different drives on Windows
        return False


class TrailError(OSError):
    pass


def append_line(trail: str, record: Mapping[str, object], repo: str) -> None:
    if _inside(trail, repo):
        raise TrailError(f"trail {trail!r} is inside the git working tree {repo!r}")
    parent = os.path.dirname(os.path.abspath(trail))
    os.makedirs(parent, exist_ok=True)
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n"
    # "a" only: never truncate, never rewrite a prior line.
    with open(trail, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def read_trail(trail: str) -> List[dict]:
    out: List[dict] = []
    with open(trail, "r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if raw:
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    continue
    return out


# ---------------------------------------------------------------------------
# boot
# ---------------------------------------------------------------------------


def _log(msg: str) -> None:
    print(f"embodi-awake: {msg}", file=sys.stderr, flush=True)


def wait_for_i2c(cfg: Config, host) -> List[str]:
    """Bounded wait on node presence (monotonic clock; wall-clock steps can't cut it short)."""
    deadline = host.monotonic() + cfg.i2c_wait_s
    while True:
        present = [n for n in cfg.i2c_nodes if host.exists(n)]
        if len(present) == len(cfg.i2c_nodes):
            return present
        if host.monotonic() >= deadline:
            return present
        host.sleep(max(0.0, min(cfg.i2c_poll_s, deadline - host.monotonic())))


def build_health(
    cfg: Config, host, state: str, unit_result: str, i2c_present: Sequence[str]
) -> Dict[str, object]:
    uptime = float(host.uptime_s())
    times = format_times(host.wall_utc() - uptime)
    values: Dict[str, object] = {
        "kind": KIND_HEALTH,
        "lane": LANE,
        "state": state,
        "boot_utc": times["boot_utc"],
        "boot_ct": times["boot_ct"],
        "uptime_s": int(uptime),
        "head": read_local_head(cfg.repo),
        "saddle": "off",
        "hi": "off",
        "feel_tap": "off",
        "binds": 0,
        "i2c_nodes": list(i2c_present),
        "ack": "unprobed",
        "probe": "never",
        "unit_result": unit_result,
    }
    return {k: values[k] for k in HEALTH_FIELDS}


def _stop_started(started: List[str], host) -> None:
    for name in reversed(started):
        host.run(["systemctl", "stop", name])  # once each; no retry


def run_boot(cfg: Config, host) -> int:
    started: List[str] = []
    present = wait_for_i2c(cfg, host)
    unit_result = "ok"
    if len(present) != len(cfg.i2c_nodes):
        unit_result = "fail:i2c_node"
    else:
        for name in cfg.services:
            if not _VALID_UNIT.match(name) or _REFUSED_SERVICE.search(name):
                _log(f"refusing service {name!r} (Saddle/HI/feel tap stay off; names must be plain units)")
                unit_result = f"fail:service:{name}"
                break
            rc = host.run(["systemctl", "start", name])
            if rc != 0:
                unit_result = f"fail:service:{name}"
                break
            started.append(name)

    state = STATE_AWAKE if unit_result == "ok" else STATE_FAIL
    record = build_health(cfg, host, state, unit_result, present)
    try:
        append_line(cfg.trail, record, cfg.repo)
    except OSError as exc:
        record["state"] = STATE_FAIL
        record["unit_result"] = "fail:write_note"
        _log(f"fail:write_note ({exc}); record not written: {json.dumps(record)}")
        _stop_started(started, host)
        return 1

    if unit_result != "ok":
        _log(f"{unit_result}; stopping (Restart=no, no retry)")
        _stop_started(started, host)
        return 1
    _log(f"{STATE_AWAKE} head={record['head']} trail={cfg.trail}")
    return 0


# ---------------------------------------------------------------------------
# ping (separate later oneshot)
# ---------------------------------------------------------------------------


def ping_payload(health: Mapping[str, object]) -> Dict[str, object]:
    return {k: health[k] for k in PING_PAYLOAD_FIELDS if k in health}


def run_ping(cfg: Config, host) -> int:
    if not cfg.ping:
        _log("ping off (default); no outbound call")
        return 0
    health: Optional[dict] = None
    try:
        for rec in read_trail(cfg.trail):
            if rec.get("kind") == KIND_HEALTH:
                health = rec
    except OSError:
        health = None

    result = "fail"
    if health is not None and cfg.ping_url.lower().startswith(("https://", "http://")):
        body = json.dumps(ping_payload(health), separators=(",", ":")).encode("utf-8")
        try:
            status = host.post_json(cfg.ping_url, body, cfg.ping_timeout_s)
            result = "ok" if 200 <= int(status) < 300 else "fail"
        except Exception:  # noqa: BLE001 - any ping failure is just ping=fail
            result = "fail"

    if health is not None:
        boot_utc = health.get("boot_utc")
    else:
        boot_utc = format_times(host.wall_utc() - float(host.uptime_s()))["boot_utc"]
    line = {"kind": KIND_PING, "lane": LANE, "boot_utc": boot_utc, "ping": result, "sink": cfg.ping_sink}
    try:
        append_line(cfg.trail, line, cfg.repo)
    except OSError as exc:
        _log(f"ping line not written ({exc}); body untouched")
    _log(f"ping={result} sink={cfg.ping_sink}")
    return 0  # a failed ping never stops anything


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(
    argv: Optional[Sequence[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    host=None,
) -> int:
    parser = argparse.ArgumentParser(prog="embodi_awake", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("boot", "ping"))
    parser.add_argument("--trail", help=f"trail path (env EMBODI_AWAKE_TRAIL; default {DEFAULT_TRAIL})")
    args = parser.parse_args(argv)
    cfg = Config.from_env(os.environ if env is None else env)
    if args.trail:
        cfg.trail = args.trail
    host = host or RealHost()
    if args.command == "boot":
        return run_boot(cfg, host)
    return run_ping(cfg, host)


if __name__ == "__main__":
    sys.exit(main())
