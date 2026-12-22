"""CLI entry: python -m HIAgent.cli …"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

# Ensure repo root on path
_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
_RK = _REPO / "EmbodI" / "ReflexKernel" / "src"
if str(_RK) not in sys.path:
    sys.path.insert(0, str(_RK))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="HIAgent — Grok (xAI API) riding ReflexKernel / Sensory Cortex"
    )
    p.add_argument(
        "--backend",
        choices=["embedded", "saddle"],
        default="embedded",
        help="Body connection mode",
    )
    p.add_argument("--model", default=None, help="xAI model id override")
    p.add_argument(
        "--saddle-url",
        default=None,
        help="Saddle base URL (backend=saddle)",
    )
    p.add_argument("--saddle-api-key", default=None)
    p.add_argument("--rk-config", default=None, help="Path to RK yaml (embedded)")
    p.add_argument("--viz", action="store_true", help="Enable pygame viz (embedded)")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument(
        "--pause-poll",
        type=float,
        default=None,
        help="Seconds after pause before asking HI to resume (default 30)",
    )

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("interactive", help="Human ↔ Grok with body tools")

    pulse = sub.add_parser("pulse", help="Autonomous feel→act loop")
    pulse.add_argument("--interval", type=float, default=None)
    pulse.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Stop after N pulses (default: run until Ctrl+C)",
    )

    once = sub.add_parser("once", help="Single user message then exit")
    once.add_argument("message", help="User message to send")

    bench = sub.add_parser(
        "bench",
        help="Direct LAN bench: read-only live signal strip + direct mind chat + session log",
    )
    # Accept the shared body options after the subcommand too (SUPPRESS keeps
    # values given before the subcommand intact).
    bench.add_argument("--backend", choices=["embedded", "saddle"], default=argparse.SUPPRESS)
    bench.add_argument("--saddle-url", default=argparse.SUPPRESS)
    bench.add_argument("--saddle-api-key", default=argparse.SUPPRESS)
    bench.add_argument("--model", default=argparse.SUPPRESS)
    bench.add_argument("--host", default="0.0.0.0", help="Bench bind address (default 0.0.0.0 = LAN)")
    bench.add_argument("--port", type=int, default=8080, help="Bench port (default 8080)")
    bench.add_argument("--log-dir", default=None, help="Session JSONL dir (default <repo>/logs/bench)")
    bench.add_argument("--poll-hz", type=float, default=4.5, help="Saddle read rate for the strip (default 4.5)")
    from HIAgent.bench.live_launch import add_live_arguments

    add_live_arguments(bench)
    bench.add_argument(
        "--token",
        default=None,
        help="Require this bench token on /bench/* (default: env EMBODI_BENCH_TOKEN; unset = open on LAN)",
    )

    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    # Load ~/.config/embodi/env (and friends) before any xAI client init
    from HIAgent.env_bootstrap import format_load_summary, load_embodi_env

    env_summary = load_embodi_env()
    if args.verbose or not env_summary.get("xai_api_key_present"):
        print(format_load_summary(env_summary))

    from HIAgent.config import load_config
    from HIAgent.loop.agent import HigherIntelligenceAgent

    overrides = {
        "backend": args.backend,
        "verbose": args.verbose,
        "enable_viz": bool(args.viz),
    }
    if args.model:
        overrides["model"] = args.model
    if args.saddle_url:
        overrides["saddle_url"] = args.saddle_url
    if args.saddle_api_key:
        overrides["saddle_api_key"] = args.saddle_api_key
    if args.rk_config:
        overrides["rk_config"] = args.rk_config
    if args.pause_poll is not None:
        overrides["pause_poll_sec"] = args.pause_poll

    # The bench rides a running Saddle by default; an explicit --backend still wins.
    if args.command == "bench":
        passed = argv if argv is not None else sys.argv[1:]
        if not any(a == "--backend" or a.startswith("--backend=") for a in passed):
            overrides["backend"] = "saddle"

    cfg = load_config(**overrides)
    agent = HigherIntelligenceAgent(cfg)

    if args.command == "bench" and getattr(args, "live", False):
        from HIAgent.bench.live_launch import run_live

        return run_live(args, cfg, HigherIntelligenceAgent)

    if args.command == "bench":
        return _run_bench(args, cfg, agent)

    print("=== HIAgent ===")
    print(f"backend={cfg.backend} model={cfg.model}")
    print(f"pause_poll_sec={cfg.pause_poll_sec}")
    print("Starting body…")
    try:
        agent.start()
    except Exception as exc:
        print(f"Failed to start: {exc}", file=sys.stderr)
        return 1
    print("Body ready.", agent.backend.status())
    if agent.session:
        print(f"Session log: {agent.session.path}")

    try:
        if args.command == "interactive":
            print(
                "\nInteractive mode. Type messages; empty line or Ctrl+C to quit.\n"
                "Grok can call tools: feel, inject_thought, pause_feed, resume_feed, …\n"
            )
            while True:
                try:
                    line = input("You> ").strip()
                except EOFError:
                    break
                if not line:
                    break
                reply = agent.turn(line)
                print(f"\nGrok> {reply}\n")

        elif args.command == "pulse":
            agent.pulse_loop(
                interval=args.interval,
                max_cycles=args.max_cycles,
            )

        elif args.command == "once":
            reply = agent.turn(args.message)
            print(reply)

    except KeyboardInterrupt:
        print("\nInterrupted.")
    finally:
        agent.stop()
        print("Stopped.")
    return 0


def _run_bench(args: argparse.Namespace, cfg: Any, agent: Any) -> int:
    """Serve the LAN bench around an already-configured HigherIntelligenceAgent."""
    from HIAgent.bench.recorder import BenchSessionRecorder
    from HIAgent.bench.server import create_bench_app, run_bench_server, token_from_env

    log_dir = Path(args.log_dir) if args.log_dir else _REPO / "logs" / "bench"
    token = args.token if args.token else token_from_env()

    print("=== Embodi LAN bench ===")
    print(f"backend={cfg.backend} model={cfg.model} saddle={cfg.saddle_url}")
    print("Starting body…")
    try:
        agent.start()
    except Exception as exc:
        print(f"Failed to start: {exc}", file=sys.stderr)
        return 1

    recorder = BenchSessionRecorder(log_dir)
    recorder.session_start(
        backend=cfg.backend,
        model=cfg.model,
        saddle_url=cfg.saddle_url,
        poll_hz=args.poll_hz,
    )
    app = create_bench_app(
        agent,
        saddle_url=cfg.saddle_url,
        saddle_api_key=cfg.saddle_api_key,
        recorder=recorder,
        poll_hz=args.poll_hz,
        token=token,
    )
    print(f"Bench: http://{args.host}:{args.port}/  (token {'required' if token else 'off'})")
    print(f"Bench log: {recorder.path}")
    print(f"Digest later: python -m HIAgent.bench.summarize {recorder.path}")
    try:
        run_bench_server(app, host=args.host, port=args.port)
    except KeyboardInterrupt:
        print("\nInterrupted.")
    finally:
        recorder.close()
        agent.stop()
        print("Stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
