"""Passive append-only bench session recording (UTC JSONL).

One file per bench session: `logs/bench/bench_YYYYMMDDTHHMMSSZ.jsonl`.
Record shape follows `HIAgent.loop.session.SessionLog`: every line is
`{"t": <event>, "ts": <UTC ISO-8601>, ...payload}`.

Events
------
`session_start`   backend / model / saddle_url / poll_hz at bench start.
`signal_sample`   read-only Saddle snapshot, logged on a per-seat state change
                    (seat appears/disappears, lingering flips, clipped flips, or
                    intensity moves by >= `force_log_delta`) or on a low-rate
                    idle heartbeat. `force_log_delta` is a *log dedup* delta
                    only; it is not a sensory threshold and nothing in the body
                    or mind reads it.
`mind_turn`       Bob's message, the exact `feel()` / body tool payloads the
                    mind saw during the turn, the mind's reply, latency.
`bench_marker`    Bob's quick note plus the concurrent sensor snapshot.
`session_end`     bench stopped.

Writes go through a background writer thread so recording never blocks the
live loop or an HTTP handler.
"""

from __future__ import annotations

import json
import queue
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

FORCE_LOG_DELTA = 0.02  # log-dedup delta only (not a sensory threshold)
HEARTBEAT_SEC = 5.0


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _seat_signature(seat: Dict[str, Any]) -> Tuple[Any, ...]:
    inten = seat.get("intensity")
    return (
        bool(seat.get("in_sensations")),
        bool(seat.get("in_feel")),
        bool(seat.get("lingering")),
        seat.get("clipped"),
        seat.get("state"),
        seat.get("raw_counts"),
        seat.get("rest_status"),
        None if inten is None else float(inten),
    )


class BenchSessionRecorder:
    def __init__(
        self,
        log_dir: str | Path,
        *,
        force_log_delta: float = FORCE_LOG_DELTA,
        heartbeat_sec: float = HEARTBEAT_SEC,
        stamp: Optional[str] = None,
    ):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = self.log_dir / f"bench_{stamp}.jsonl"
        self.force_log_delta = float(force_log_delta)
        self.heartbeat_sec = float(heartbeat_sec)
        self._q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._lock = threading.Lock()
        self._last_sig: Optional[Dict[str, Any]] = None
        self._last_logged_mono: Optional[float] = None
        self._closed = False
        self.counts: Dict[str, int] = {}
        self._fp = open(self.path, "a", encoding="utf-8")
        self._writer = threading.Thread(
            target=self._drain, name="bench-recorder", daemon=True
        )
        self._writer.start()

    # -- writer thread -------------------------------------------------
    def _drain(self) -> None:
        while True:
            rec = self._q.get()
            try:
                if rec is None:
                    return
                self._fp.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")
                self._fp.flush()
            finally:
                self._q.task_done()

    def _enqueue(self, event_type: str, ts: Optional[str] = None, **payload: Any) -> None:
        rec: Dict[str, Any] = {"t": event_type, "ts": ts or utc_now_iso(), **payload}
        with self._lock:
            if self._closed:
                return
            self.counts[event_type] = self.counts.get(event_type, 0) + 1
            self._q.put(rec)

    def flush(self, timeout: float = 5.0) -> None:
        """Block until queued records are on disk (tests / shutdown only)."""
        done = threading.Event()

        def _wait() -> None:
            self._q.join()
            done.set()

        t = threading.Thread(target=_wait, daemon=True)
        t.start()
        done.wait(timeout)

    # -- events --------------------------------------------------------
    def session_start(self, **payload: Any) -> None:
        self._enqueue("session_start", **payload)

    def observe_signal(
        self, snapshot: Dict[str, Any], *, now_mono: float
    ) -> Optional[str]:
        """Feed one telemetry snapshot; returns the log reason if it was logged."""
        if not snapshot.get("saddle_reachable", False):
            key = {"__saddle__": ("unreachable",)}
            if self._last_sig != key:
                self._last_sig = key
                self._last_logged_mono = now_mono
                self._enqueue(
                    "signal_sample",
                    ts=snapshot.get("ts"),
                    reason="saddle_unreachable",
                    saddle_error=snapshot.get("saddle_error"),
                    seats=[],
                )
                return "saddle_unreachable"
            return None
        seats = list(snapshot.get("seats") or [])
        changed, names = self._changed(seats)
        reason: Optional[str] = None
        if changed:
            reason = "change" if self._last_logged_mono is not None else "start"
        elif (
            self._last_logged_mono is None
            or now_mono - self._last_logged_mono >= self.heartbeat_sec
        ):
            reason = "heartbeat"
        if reason is None:
            return None
        self._last_logged_mono = now_mono
        self._enqueue(
            "signal_sample",
            ts=snapshot.get("ts"),
            reason=reason,
            changed=names if changed else [],
            seats=seats,
            feel=snapshot.get("feel"),
        )
        return reason

    def _changed(self, seats: List[Dict[str, Any]]) -> Tuple[bool, List[str]]:
        sig = {str(s.get("seat")): _seat_signature(s) for s in seats}
        prev = self._last_sig
        if prev is None or "__saddle__" in prev:
            self._last_sig = sig
            return True, sorted(sig)
        changed: List[str] = []
        for name in set(sig) | set(prev):
            a, b = prev.get(name), sig.get(name)
            if a is None or b is None:
                changed.append(name)
                continue
            if a[:-1] != b[:-1]:
                changed.append(name)
                continue
            fa, fb = a[-1], b[-1]
            if (fa is None) != (fb is None):
                changed.append(name)
            elif (
                fa is not None
                and fb is not None
                and abs(fb - fa) >= self.force_log_delta
            ):
                changed.append(name)
        if changed:
            # Compare future deltas against the last *logged* state so slow
            # drift still gets logged once it accumulates past the delta.
            self._last_sig = sig
        return bool(changed), sorted(changed)

    def mind_turn(
        self,
        *,
        user: str,
        reply: str,
        latency_ms: float,
        feel_payloads: Optional[List[Dict[str, Any]]] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        error: Optional[str] = None,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> None:
        before = None
        if snapshot is not None:
            before = {"seats": snapshot.get("seats", []), "feel": snapshot.get("feel")}
        self._enqueue(
            "mind_turn",
            user=user,
            reply=reply,
            latency_ms=round(float(latency_ms), 1),
            feel_payloads=feel_payloads or [],
            tool_calls=tool_calls or [],
            error=error,
            snapshot_before=before,
        )

    def bench_marker(
        self,
        *,
        label: str = "",
        note: str = "",
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ts = utc_now_iso()
        snap = None
        if snapshot is not None:
            snap = {
                "ts": snapshot.get("ts"),
                "seats": snapshot.get("seats", []),
                "feel": snapshot.get("feel"),
            }
        self._enqueue("bench_marker", ts=ts, label=label, note=note, snapshot=snap)
        return {"ts": ts, "label": label, "note": note, "snapshot": snap}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.counts["session_end"] = self.counts.get("session_end", 0) + 1
            self._q.put({"t": "session_end", "ts": utc_now_iso()})
            self._closed = True
            self._q.put(None)
        self._writer.join(timeout=5.0)
        try:
            self._fp.close()
        except Exception:
            pass
