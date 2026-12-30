"""Ears witness record (H-an option a): a sitting leaves its own record.

A read-only observer of the live ears' Stream A. It subscribes to the hop tee
as an ordinary Stream B subscriber (bounded queue; publish never waits on it)
and, on its own thread, writes each Stream A record as one JSONL line to
logs/bench/ears_<UTC>.jsonl. Lines carry the header, ok/reason, hold and
envelope from the bank pattern. Audio samples are never written: the
subscriber's HopRecord samples are dropped unread.

Gaps are written as gaps (EAR_OPENED, READ_ERROR, EARS_ABSENT, TEE_OVERRUN and
any other gap reason the tee publishes). Nothing is filled or interpolated.

If the writer falls behind, the subscriber queue fills and the tee coalesces a
TEE_OVERRUN marker. The lost records are still in Stream A (kept for
STREAM_A_LOG_HOPS), so they are recovered from there by hop_index. Only records
that Stream A itself has already dropped become a TEE_OVERRUN gap row.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .auditory_hop_tee import DEFAULT_QUEUE_HOPS, REASON_TEE_OVERRUN, HopTee, StreamARecord

ENV_RUN_STAMP = "EMBODI_BENCH_RUN_STAMP"
ENV_LOG_DIR = "EMBODI_BENCH_LOG_DIR"

# Writer poll period. Not a threshold: it only paces the witness thread and
# never touches the ear. PLACEHOLDER until Bob sets it (matches one 50 ms hop).
EARS_WITNESS_POLL_S: float = 0.05

_REPO = Path(__file__).resolve().parents[5]


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def default_log_dir() -> Path:
    env = os.environ.get(ENV_LOG_DIR)
    return Path(env) if env else _REPO / "logs" / "bench"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def line_for(rec: StreamARecord, run_id: str) -> Dict[str, Any]:
    h = rec.header
    pattern = rec.pattern if rec.ok and isinstance(rec.pattern, dict) else None
    return {
        "t": "ear_hop" if rec.ok else "ear_gap",
        "ts": _utc_now_iso(),
        "run_id": run_id,
        "header": {
            "provenance": h.provenance,
            "source_path": h.source_path,
            "session_id": h.session_id,
            "hop_index": h.hop_index,
            "t_read": h.t_read,
        },
        "ok": bool(rec.ok),
        "reason": rec.reason,
        "hold": pattern.get("hold") if pattern is not None else None,
        "envelope": pattern.get("envelope") if pattern is not None else None,
    }


def overrun_line(run_id: str, start: int, end: int, header: Any) -> Dict[str, Any]:
    return {
        "t": "ear_gap",
        "ts": _utc_now_iso(),
        "run_id": run_id,
        "header": {
            "provenance": header.provenance,
            "source_path": header.source_path,
            "session_id": header.session_id,
            "hop_index": start,
            "t_read": header.t_read,
        },
        "ok": False,
        "reason": REASON_TEE_OVERRUN,
        "hold": None,
        "envelope": None,
        "gap_hop_start": start,
        "gap_hop_end": end,
    }


class EarsWitness:
    """Observer thread writing Stream A records to one JSONL file."""

    def __init__(
        self,
        tee: HopTee,
        *,
        log_dir: Optional[Path] = None,
        run_stamp: Optional[str] = None,
        poll_s: float = EARS_WITNESS_POLL_S,
    ) -> None:
        self.tee = tee
        self.run_stamp = run_stamp or os.environ.get(ENV_RUN_STAMP) or utc_stamp()
        self.log_dir = Path(log_dir) if log_dir is not None else default_log_dir()
        self.path = self.log_dir / f"ears_{self.run_stamp}.jsonl"
        self.poll_s = float(poll_s)
        self._sub = tee.subscribe("ears_witness", max_queue=DEFAULT_QUEUE_HOPS)
        self._next = 0  # next hop_index not yet written
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._fp = None
        self.lines_written = 0
        self.write_errors = 0

    def start(self) -> "EarsWitness":
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._fp = open(self.path, "a", encoding="utf-8")
        self._thread = threading.Thread(target=self._run, name="ears-witness", daemon=True)
        self._thread.start()
        return self

    def _write(self, line: Dict[str, Any]) -> None:
        if self._fp is None:
            return
        try:
            self._fp.write(json.dumps(line, separators=(",", ":")) + "\n")
            self._fp.flush()
            self.lines_written += 1
        except Exception:
            self.write_errors += 1

    def pump(self) -> None:
        """Write every Stream A record not yet written, in hop order."""
        drained = self._sub.drain()  # frees the subscriber queue; samples dropped here
        snap = self.tee.snapshot_stream_a()
        by_index = {r.header.hop_index: r for r in snap}
        end = self.tee.next_hop_index
        if end <= self._next:
            return
        oldest = snap[0].header.hop_index if snap else end
        i = self._next
        while i < end:
            rec = by_index.get(i)
            if rec is not None:
                self._write(line_for(rec, self.run_stamp))
                i += 1
                continue
            if i < oldest:
                # Stream A already dropped it and the subscriber did not hold it.
                j = min(oldest, end) - 1
                self._write(overrun_line(self.run_stamp, i, j, snap[0].header if snap else drained[0].header if drained else _NullHeader(self.tee)))
                i = j + 1
                continue
            break  # not published into Stream A yet (should not happen)
        self._next = i

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.pump()
            except Exception:
                self.write_errors += 1
            self._stop.wait(self.poll_s)
        try:
            self.pump()
        except Exception:
            self.write_errors += 1

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=5.0)
        self._thread = None
        try:
            self._sub.close()
        except Exception:
            pass
        if self._fp is not None:
            try:
                self._fp.close()
            except Exception:
                pass
            self._fp = None


class _NullHeader:
    def __init__(self, tee: HopTee) -> None:
        self.provenance = tee.provenance
        self.source_path = tee.source_path
        self.session_id = tee.session_id
        self.t_read = 0.0


def start_ears_witness(ears: Any) -> Optional[EarsWitness]:
    """Start the witness for a started LiveAuditoryPath. Never raises."""
    try:
        tee = getattr(ears, "hop_tee", None)
        if tee is None:
            return None
        return EarsWitness(tee).start()
    except Exception as exc:
        print(f"Ears witness not started: {exc}")
        return None
