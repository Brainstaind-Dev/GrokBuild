"""One command: live ADS1115 Saddle (self-ticking) + Direct Zero-Relay LAN Bench.

    python -m HIAgent bench --live

Starts standalone Saddle as a managed child
(python -m scripts.server --config configs/front_fsr_4ch_live.yaml --host 127.0.0.1
--port <saddle-port> --tick-hz 5), waits for GET /health, then serves the bench on
0.0.0.0:8080 pointed at that Saddle. Ctrl-C / SIGTERM stops the bench first (so
session_end is flushed to the JSONL and the Markdown digest is written), then sends
SIGTERM to Saddle (SIGKILL only after a timeout).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_REPO = Path(__file__).resolve().parents[2]
_RK = _REPO / "EmbodI" / "ReflexKernel"
DEFAULT_SADDLE_CONFIG = _RK / "configs" / "front_fsr_4ch_live.yaml"
LIVE_EARS_SADDLE_CONFIG = _RK / "configs" / "front_fsr_4ch_live_ears.yaml"


def lan_ip() -> str:
    """Best-effort primary LAN IPv4 of this host (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return str(s.getsockname()[0])
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def resolve_api_key(flag: Optional[str], environ: Optional[Dict[str, str]] = None) -> str:
    """--saddle-api-key > SADDLE_API_KEY > REFLEXKERNEL_API_KEY > ephemeral per-session key."""
    env = os.environ if environ is None else environ
    for candidate in (flag, env.get("SADDLE_API_KEY"), env.get("REFLEXKERNEL_API_KEY")):
        if candidate:
            return str(candidate)
    return secrets.token_urlsafe(24)


def saddle_command(
    python: str,
    config: Path,
    port: int,
    tick_hz: float,
) -> List[str]:
    return [
        python,
        "-m",
        "scripts.server",
        "--config",
        str(config),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--tick-hz",
        repr(float(tick_hz)),
    ]


def _child_setup() -> None:
    # Ask the kernel to SIGTERM Saddle if the launcher dies without cleanup (Linux).
    try:
        import ctypes

        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except Exception:
        pass


class SaddleChild:
    def __init__(
        self, cmd: List[str], api_key: str, cwd: Path = _RK, run_env: Optional[Dict[str, str]] = None
    ) -> None:
        env = dict(os.environ)
        if run_env:
            env.update(run_env)
        env["REFLEXKERNEL_API_KEY"] = api_key
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            preexec_fn=_child_setup if sys.platform.startswith("linux") else None,
        )
        self.lines: List[str] = []
        self._reader = threading.Thread(target=self._pump, daemon=True, name="saddle-log")
        self._reader.start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for raw in iter(self.proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            self.lines.append(line)
            print("[saddle] " + line, flush=True)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self, timeout: float = 10.0) -> Optional[int]:
        if self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                print("[launch] Saddle did not exit after SIGTERM; sending SIGKILL", flush=True)
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        self._reader.join(timeout=2.0)
        return self.proc.returncode


def health(base_url: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(base_url + "/health", timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def wait_for_saddle(child: SaddleChild, base_url: str, timeout: float) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not child.alive():
            child._reader.join(timeout=2.0)
            raise RuntimeError(
                "Saddle exited during startup (exit code " + str(child.proc.returncode) + "); see [saddle] output above"
            )
        h = health(base_url)
        if h is not None and h.get("status") == "ok":
            return h
        time.sleep(0.2)
    raise RuntimeError("Saddle did not become healthy within " + str(timeout) + " s")


def write_digest(jsonl: Path) -> Optional[Path]:
    from HIAgent.bench.summarize import load_records, render_ears_section, render_markdown

    if not jsonl.is_file():
        return None
    out = jsonl.with_suffix(".md")
    md = render_markdown(load_records(jsonl), source=str(jsonl))
    ears = render_ears_section(jsonl)
    if ears:
        md = md.rstrip("\n") + "\n\n" + "\n".join(ears).rstrip() + "\n"
    out.write_text(md, encoding="utf-8")
    return out


def add_live_arguments(bench: Any) -> None:
    g = bench.add_argument_group("live single-command launch (Saddle + bench)")
    g.add_argument(
        "--live",
        action="store_true",
        help="Also start standalone Saddle on the live 4-ch ADS1115 config with the background tick, then the bench",
    )
    g.add_argument("--saddle-config", default=str(DEFAULT_SADDLE_CONFIG), help="Saddle config for --live")
    g.add_argument(
        "--ears",
        action="store_true",
        help="With --live, start Saddle on the opt-in live ears config (front_fsr_4ch_live_ears.yaml) so the sitting leaves an ears witness record",
    )
    g.add_argument("--saddle-port", type=int, default=None, help="Saddle port for --live (default: a free port)")
    g.add_argument("--tick-hz", type=float, default=5.0, help="Saddle background tick rate for --live (default 5; 0 disables)")
    g.add_argument("--saddle-timeout", type=float, default=60.0, help="Seconds to wait for Saddle /health (default 60)")


def run_live(
    args: Any,
    cfg: Any,
    agent_factory: Callable[[Any], Any],
    *,
    serve: Optional[Callable[[Any, str, int, threading.Event], None]] = None,
) -> int:
    import uvicorn

    from HIAgent.bench.recorder import BenchSessionRecorder
    from HIAgent.bench.server import create_bench_app, token_from_env

    tick_hz = float(args.tick_hz)
    if not math.isfinite(tick_hz) or tick_hz < 0:
        print("[launch] --tick-hz must be a finite number >= 0", file=sys.stderr)
        return 2
    config = Path(args.saddle_config)
    if getattr(args, "ears", False) and config == DEFAULT_SADDLE_CONFIG:
        config = LIVE_EARS_SADDLE_CONFIG
    if not config.is_file():
        print("[launch] Saddle config not found: " + str(config), file=sys.stderr)
        return 2
    bench_host, bench_port = args.host, int(args.port)
    if not port_free(bench_host if bench_host != "0.0.0.0" else "0.0.0.0", bench_port):
        print("[launch] bench port " + str(bench_port) + " is already in use", file=sys.stderr)
        return 2
    saddle_port = args.saddle_port if args.saddle_port is not None else pick_free_port()
    if not port_free("127.0.0.1", saddle_port):
        print("[launch] Saddle port " + str(saddle_port) + " is already in use", file=sys.stderr)
        return 2

    api_key = resolve_api_key(getattr(args, "saddle_api_key", None))
    saddle_url = "http://127.0.0.1:" + str(saddle_port)
    cmd = saddle_command(sys.executable, config, saddle_port, tick_hz)

    print("=== Embodi live bench (Saddle + Direct LAN bench) ===", flush=True)
    print("[launch] starting Saddle: " + " ".join(cmd[1:]), flush=True)
    log_dir = Path(args.log_dir) if args.log_dir else _REPO / "logs" / "bench"
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    child = SaddleChild(cmd, api_key, run_env={"EMBODI_BENCH_RUN_STAMP": run_stamp, "EMBODI_BENCH_LOG_DIR": str(log_dir)})
    print("[launch] Saddle pid " + str(child.pid), flush=True)

    recorder = None
    agent = None
    rc = 0
    stop = threading.Event()
    prev_term = signal.getsignal(signal.SIGTERM)
    try:
        h = wait_for_saddle(child, saddle_url, float(args.saddle_timeout))
        print(
            "[launch] Saddle healthy at " + saddle_url + ": background_tick_hz="
            + str(h.get("background_tick_hz")) + " background_tick_alive=" + str(h.get("background_tick_alive")),
            flush=True,
        )

        cfg.backend = "saddle"
        cfg.saddle_url = saddle_url
        cfg.saddle_api_key = api_key
        agent = agent_factory(cfg)
        agent.start()

        token = args.token if args.token else token_from_env()
        recorder = BenchSessionRecorder(log_dir, stamp=run_stamp)
        recorder.session_start(backend="saddle", model=cfg.model, saddle_url=saddle_url, poll_hz=args.poll_hz)
        app = create_bench_app(
            agent,
            saddle_url=saddle_url,
            saddle_api_key=api_key,
            recorder=recorder,
            poll_hz=args.poll_hz,
            token=token,
        )

        server = uvicorn.Server(uvicorn.Config(app, host=bench_host, port=bench_port, log_level="info"))
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def _on_term(signum: int, frame: Any) -> None:
            stop.set()

        signal.signal(signal.SIGTERM, _on_term)

        def _watch() -> None:
            announced = False
            while not stop.is_set():
                if not child.alive():
                    print("[launch] Saddle exited unexpectedly (exit code " + str(child.proc.returncode) + "); stopping bench", flush=True)
                    rc_holder["rc"] = 1
                    stop.set()
                    server.should_exit = True
                    return
                if server.started and not announced:
                    announced = True
                    url_host = lan_ip() if bench_host == "0.0.0.0" else bench_host
                    print("[launch] Bench ready: http://" + url_host + ":" + str(bench_port) + "/  (token " + ("required" if token else "off") + ")", flush=True)
                    print("[launch] Bench log: " + str(recorder.path), flush=True)
                    print("[launch] Ctrl-C stops the bench, writes the digest, then stops Saddle.", flush=True)
                time.sleep(0.2)
            server.should_exit = True

        rc_holder = {"rc": 0}
        watcher = threading.Thread(target=_watch, daemon=True, name="launch-watch")
        watcher.start()
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        stop.set()
        watcher.join(timeout=3.0)
        rc = rc_holder["rc"]
    except KeyboardInterrupt:
        print("\n[launch] interrupted during startup", flush=True)
        rc = 130
    except Exception as exc:
        print("[launch] failed: " + str(exc), file=sys.stderr, flush=True)
        rc = 1
    finally:
        stop.set()
        if recorder is not None:
            recorder.close()
            try:
                digest = write_digest(Path(recorder.path))
                if digest is not None:
                    print("[launch] session log: " + str(recorder.path), flush=True)
                    print("[launch] digest: " + str(digest), flush=True)
            except Exception as exc:
                print("[launch] digest failed: " + str(exc), file=sys.stderr, flush=True)
        if agent is not None:
            try:
                agent.stop()
            except Exception:
                pass
        code = child.stop()
        print("[launch] Saddle pid " + str(child.pid) + " exited (code " + str(code) + ")", flush=True)
        try:
            signal.signal(signal.SIGTERM, prev_term)
        except Exception:
            pass
        print("[launch] stopped.", flush=True)
    return rc
