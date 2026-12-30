"""Post-session Markdown digest for a bench JSONL log.

    python -m HIAgent.bench.summarize logs/bench/bench_YYYYMMDDTHHMMSSZ.jsonl [--out digest.md]

Reads only the bench log. "Delivered" below means Saddle listed the seat in its
sensations; that is the body's own output, not a threshold invented here.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def load_records(path: str | Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _parse_ts(ts: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


def _fmt_dur(seconds: Optional[float]) -> str:
    if seconds is None:
        return "n/a"
    seconds = max(0.0, seconds)
    m, s = divmod(int(round(seconds)), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def _num(x: Any, d: int = 3) -> str:
    if x is None:
        return "n/a"
    try:
        return f"{float(x):.{d}f}"
    except (TypeError, ValueError):
        return str(x)


def _short(text: Any, n: int = 400) -> str:
    s = str(text or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _seat_map(sample: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(s.get("seat")): s for s in (sample.get("seats") or []) if isinstance(s, dict)}


def channel_summaries(samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    names: List[str] = []
    for smp in samples:
        for name in _seat_map(smp):
            if name not in names:
                names.append(name)
    out = []
    for name in names:
        intervals: List[Dict[str, Any]] = []
        cur: Optional[Dict[str, Any]] = None
        delivered_flags: List[bool] = []
        peak_intensity: Optional[float] = None
        peak_raw: Optional[int] = None
        clip_samples = 0
        afterglow_samples = 0
        present_samples = 0
        rest_statuses: List[str] = []
        channel = None
        last_ts = None
        for smp in samples:
            seat = _seat_map(smp).get(name)
            ts = smp.get("ts")
            last_ts = ts
            if seat is None:
                delivered = False
            else:
                if channel is None:
                    channel = seat.get("channel")
                lingering = bool(seat.get("lingering"))
                delivered = bool(seat.get("in_sensations")) and not lingering
                if lingering:
                    afterglow_samples += 1
                inten = seat.get("intensity")
                if inten is not None:
                    peak_intensity = float(inten) if peak_intensity is None else max(peak_intensity, float(inten))
                raw = seat.get("raw_counts")
                if isinstance(raw, int):
                    peak_raw = raw if peak_raw is None else max(peak_raw, raw)
                if seat.get("clipped") is True:
                    clip_samples += 1
                if seat.get("state") == "PRESENT":
                    present_samples += 1
                rs = seat.get("rest_status")
                if rs and str(rs) not in rest_statuses:
                    rest_statuses.append(str(rs))
            delivered_flags.append(delivered)
            if delivered and cur is None:
                cur = {"start": ts, "end": ts, "peak": seat.get("intensity") if seat else None, "samples": 1}
            elif delivered and cur is not None:
                cur["end"] = ts
                cur["samples"] += 1
                inten = seat.get("intensity") if seat else None
                if inten is not None and (cur["peak"] is None or float(inten) > float(cur["peak"])):
                    cur["peak"] = inten
            elif not delivered and cur is not None:
                cur["released_by"] = ts
                intervals.append(cur)
                cur = None
        if cur is not None:
            cur["released_by"] = None
            cur["open_at_end"] = last_ts
            intervals.append(cur)
        always_delivered = bool(delivered_flags) and all(delivered_flags)
        out.append(
            {
                "seat": name,
                "channel": channel,
                "samples": len(delivered_flags),
                "delivered_samples": sum(delivered_flags),
                "intervals": intervals,
                "peak_intensity": peak_intensity,
                "peak_raw": peak_raw,
                "clip_samples": clip_samples,
                "present_samples": present_samples,
                "rest_statuses": rest_statuses,
                "afterglow_samples": afterglow_samples,
                "baseline_never_quiet": always_delivered,
            }
        )
    return out


def _feel_zones_seen(turn: Dict[str, Any]) -> List[str]:
    zones: List[str] = []
    for fp in turn.get("feel_payloads") or []:
        res = fp.get("result") if isinstance(fp, dict) else None
        exp = (res or {}).get("experience") if isinstance(res, dict) else None
        for s in ((exp or {}).get("salient_sensations") or []) if isinstance(exp, dict) else []:
            z = s.get("zone") if isinstance(s, dict) else None
            if z and z not in zones:
                zones.append(str(z))
    for tc in turn.get("tool_calls") or []:
        if isinstance(tc, dict) and tc.get("name") == "feel":
            res = tc.get("result")
            line = res.get("feel_line") if isinstance(res, dict) else None
            if line and f"feel(): {line}" not in zones:
                zones.append(f"feel(): {line}")
    return zones


def render_markdown(records: List[Dict[str, Any]], source: str = "") -> str:
    start = next((r for r in records if r.get("t") == "session_start"), None)
    end = next((r for r in reversed(records) if r.get("t") == "session_end"), None)
    first_ts = records[0].get("ts") if records else None
    last_ts = records[-1].get("ts") if records else None
    t0 = _parse_ts((start or {}).get("ts") or first_ts)
    t1 = _parse_ts((end or {}).get("ts") or last_ts)
    dur = (t1 - t0).total_seconds() if t0 and t1 else None

    samples = [r for r in records if r.get("t") == "signal_sample"]
    turns = [r for r in records if r.get("t") == "mind_turn"]
    markers = [r for r in records if r.get("t") == "bench_marker"]
    unreachable = [r for r in samples if r.get("reason") == "saddle_unreachable"]

    L: List[str] = []
    L.append("# Embodi bench session digest")
    L.append("")
    if source:
        L.append(f"- Log: `{source}`")
    L.append(f"- Start (UTC): {(start or {}).get('ts') or first_ts or 'n/a'}")
    L.append(f"- End (UTC): {(end or {}).get('ts') or last_ts or 'n/a'}")
    L.append(f"- Duration: {_fmt_dur(dur)}")
    if start:
        L.append(
            f"- Backend: {start.get('backend', 'n/a')} · model: {start.get('model', 'n/a')} · "
            f"Saddle: {start.get('saddle_url', 'n/a')} · poll: {start.get('poll_hz', 'n/a')} Hz"
        )
    L.append(
        f"- Records: {len(samples)} signal samples "
        f"({sum(1 for s in samples if s.get('reason') == 'change')} on change, "
        f"{sum(1 for s in samples if s.get('reason') == 'heartbeat')} heartbeats, "
        f"{len(unreachable)} Saddle-unreachable), {len(turns)} mind turns, {len(markers)} markers"
    )
    L.append("")

    L.append("## Per-seat signal summary")
    L.append("")
    chans = channel_summaries([s for s in samples if s.get("reason") != "saddle_unreachable"])
    if not chans:
        L.append("_No signal samples recorded._")
    else:
        L.append("| Seat | Ch | Delivered samples | PRESENT samples | Rest status | Press intervals | Peak intensity | Peak raw | Clipped samples | Afterglow samples | Flags |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for c in chans:
            flags = []
            if c["baseline_never_quiet"]:
                flags.append("delivered in every sample (check resting preload)")
            if c["clip_samples"]:
                flags.append("clipped")
            L.append(
                f"| {c['seat']} | {'A' + str(c['channel']) if c['channel'] is not None else 'n/a'} | "
                f"{c['delivered_samples']}/{c['samples']} | {c['present_samples']} | "
                f"{', '.join(c['rest_statuses']) or 'n/a'} | {len(c['intervals'])} | "
                f"{_num(c['peak_intensity'])} | {c['peak_raw'] if c['peak_raw'] is not None else 'n/a'} | "
                f"{c['clip_samples']} | {c['afterglow_samples']} | {'; '.join(flags) or '—'} |"
            )
        L.append("")
        for c in chans:
            if not c["intervals"]:
                continue
            L.append(f"**{c['seat']}** press intervals (UTC):")
            for iv in c["intervals"]:
                tail = f"released by {iv.get('released_by')}" if iv.get("released_by") else "still delivered at end"
                L.append(
                    f"- {iv.get('start')} → {iv.get('end')} ({tail}), peak intensity {_num(iv.get('peak'))}, "
                    f"{iv.get('samples')} logged samples"
                )
            L.append("")
    L.append(
        "_Raw counts, residual PRESENT/QUIET, rest_status and clipped come from Saddle's read-only "
        "afferent snapshot; with an older Saddle (fallback to sensations + experience) they show as n/a._"
    )
    L.append("")

    L.append("## Timeline: markers and mind turns")
    L.append("")
    events = sorted(markers + turns, key=lambda r: str(r.get("ts")))
    if not events:
        L.append("_No markers or mind turns._")
    for r in events:
        if r.get("t") == "bench_marker":
            label = f" [{r.get('label')}]" if r.get("label") else ""
            L.append(f"### {r.get('ts')} · marker{label}")
            L.append("")
            L.append(f"- Note: {_short(r.get('note')) or '—'}")
            snap = r.get("snapshot") or {}
            delivered = [
                f"{s.get('seat')} {_num(s.get('intensity'), 2)}"
                for s in (snap.get("seats") or [])
                if isinstance(s, dict) and s.get("in_sensations")
            ]
            L.append(f"- Seats in sensations at marker: {', '.join(delivered) or 'none'}")
            feel = snap.get("feel") or {}
            if feel.get("feel_line"):
                L.append(f"- Feel line: `{feel.get('feel_line')}`")
        else:
            L.append(f"### {r.get('ts')} · mind turn · {_num(r.get('latency_ms'), 0)} ms")
            L.append("")
            L.append(f"- Bob: {_short(r.get('user'))}")
            seen = _feel_zones_seen(r)
            L.append(f"- feel() delivered: {'; '.join(seen) if seen else 'no feel payload captured'}")
            before = r.get("snapshot_before") or {}
            delivered = [
                f"{s.get('seat')} {_num(s.get('intensity'), 2)}"
                for s in (before.get("seats") or [])
                if isinstance(s, dict) and s.get("in_sensations")
            ]
            if before:
                L.append(f"- Seats in sensations before turn: {', '.join(delivered) or 'none'}")
            if r.get("error"):
                L.append(f"- Error: {_short(r.get('error'))}")
            L.append(f"- Mind: {_short(r.get('reply'), 800)}")
        L.append("")
    return "\n".join(L).rstrip() + "\n"


def ears_path_for(bench_jsonl: str | Path) -> Path:
    """Sibling ears witness file for a bench log: bench_<UTC>.jsonl -> ears_<UTC>.jsonl."""
    p = Path(bench_jsonl)
    name = p.name
    if name.startswith("bench_"):
        name = "ears_" + name[len("bench_"):]
    return p.with_name(name)


def ears_summary(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Hop count, holds per state, gaps by kind, envelope max per channel."""
    hops = 0
    holds: Dict[str, int] = {}
    gaps: Dict[str, int] = {}
    env_max: Dict[str, float] = {}
    for r in records:
        if r.get("ok"):
            hops += 1
            hold = r.get("hold")
            if hold is not None:
                holds[str(hold)] = holds.get(str(hold), 0) + 1
            env = r.get("envelope")
            if isinstance(env, (int, float)) and not isinstance(env, bool):
                ch = str((r.get("header") or {}).get("source_path") or "unknown")
                env_max[ch] = max(env_max.get(ch, float("-inf")), float(env))
        else:
            reason = str(r.get("reason") or "unknown")
            n = 1
            if r.get("gap_hop_start") is not None and r.get("gap_hop_end") is not None:
                n = int(r["gap_hop_end"]) - int(r["gap_hop_start"]) + 1
            gaps[reason] = gaps.get(reason, 0) + n
    return {"hops": hops, "holds": holds, "gaps": gaps, "envelope_max": env_max}


def render_ears_section(bench_jsonl: str | Path) -> List[str]:
    path = ears_path_for(bench_jsonl)
    if not path.is_file():
        return []
    s = ears_summary(load_records(path))
    L = ["## Ears witness", "", f"- Ears log: `{path}`"]
    L.append(f"- Hops heard: {s['hops']}")
    L.append("- Holds per state: " + (", ".join(f"{k} {v}" for k, v in s["holds"].items()) or "none"))
    L.append("- Gaps by kind: " + (", ".join(f"{k} {v}" for k, v in s["gaps"].items()) or "none"))
    L.append("- Envelope max per channel: " + (", ".join(f"{k} {_num(v)}" for k, v in s["envelope_max"].items()) or "n/a"))
    L.append("")
    return L


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Render a Markdown digest of a bench JSONL session log")
    p.add_argument("jsonl", help="Path to bench_YYYYMMDDTHHMMSSZ.jsonl")
    p.add_argument("--out", default=None, help="Write Markdown here (default: stdout)")
    args = p.parse_args(argv)
    path = Path(args.jsonl)
    if not path.is_file():
        print(f"not found: {path}", file=sys.stderr)
        return 1
    md = render_markdown(load_records(path), source=str(path))
    ears = render_ears_section(path)
    if ears:
        md = md.rstrip("\n") + "\n\n" + "\n".join(ears).rstrip() + "\n"
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
