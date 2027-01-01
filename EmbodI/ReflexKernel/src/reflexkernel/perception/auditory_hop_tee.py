"""Stage 1 (Voice) H-o - single-capture 16 kHz hop tee + monotonic join header.

Spec: Crosstalk main papers/2026-12-22-madwizard-stage1-voice-two-stream-tap.md.
Bob chose the side-by-side peer framing (Eve chat, Tue 2026-12-22 9:27 PM CT).

One capture, two taps, joined above the cord:
  - ONE capture owner. The ICS-43434 adapter (hardware) or the virtual sim
    stepper below is the only thing that reads audio. Stream B (the parallel
    speech reader) never opens I2S; it only subscribes to this tee.
  - The fork happens right after the owner validates an 800-sample (50 ms)
    16 kHz hop, and Stream A (core.tick_bank, felt presence) has run on it.
    Faulted hops are forked as gap markers and never reach the bank.
  - Every record carries the monotonic join header
    (provenance, source_path, session_id, hop_index, t_read) plus ok / reason.
    hop_index counts every step of the owner, ok or faulted, from 0.
  - Non-blocking, non-erasing: each Stream B subscriber owns a bounded queue.
    Publishing never waits on a subscriber; when a queue is full the record
    is not delivered to THAT subscriber and an explicit TEE_OVERRUN gap marker
    is queued for it, so it can never stitch across the loss. Subscribers are
    isolated from each other and from Stream A; publish never raises.
  - Side by side as peers: Stream A arrives live every 50 ms whether or not
    words ever decode. A Stream B SpeechSpan attaches back to its true
    [hop_start..hop_end] / [t_start..t_end] window via
    (provenance, source_path, session_id). Joining copies Stream A records; it
    never rewrites, weights, or suppresses either stream.

Never rides AfferentBus. No words, labels or thresholds are produced here.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from . import auditory_bank_core as core
from . import virtual_auditory_bank as vab

SAMPLE_RATE: int = core.SAMPLE_RATE
HOP: int = core.HOP
HOP_S: float = HOP / SAMPLE_RATE

# Tee-side gap reasons (owner faults reuse ResidualReason values verbatim).
REASON_TEE_OVERRUN: str = "TEE_OVERRUN"  # subscriber queue full: record not delivered
REASON_INVALID_HOP: str = "INVALID_HOP"  # virtual sim: wrong shape / non-finite hop

# Stream B span status (spec: words / no_words / gap_interrupted / decoder_fault, H-s).
STATUS_WORDS: str = "words"
STATUS_NO_WORDS: str = "no_words"
STATUS_GAP_INTERRUPTED: str = "gap_interrupted"
STATUS_DECODER_FAULT: str = "decoder_fault"
SPAN_STATUSES = frozenset({
    STATUS_WORDS,
    STATUS_NO_WORDS,
    STATUS_GAP_INTERRUPTED,
    STATUS_DECODER_FAULT,
})

# Bob's framing: the two streams are peers, presented side by side.
FRAMING_SIDE_BY_SIDE: str = "side_by_side"

DEFAULT_QUEUE_HOPS: int = 200  # 10 s of 50 ms records per subscriber
STREAM_A_LOG_HOPS: int = 6000  # 5 min of Stream A records kept for the join


def _reason_str(reason: Any) -> Optional[str]:
    if reason is None:
        return None
    return str(getattr(reason, "value", reason))


def _readonly_copy(hop: Any) -> np.ndarray:
    x = np.array(hop, dtype=np.float64, copy=True)
    x.setflags(write=False)
    return x


# ------------------------------------------------------------------ records


@dataclass(frozen=True)
class HopHeader:
    """Monotonic join header carried by every teed step."""

    provenance: str
    source_path: str
    session_id: str
    hop_index: int
    t_read: float  # time.monotonic() seconds when the owner finished this step

    @property
    def stream_key(self) -> Tuple[str, str, str]:
        return (self.provenance, self.source_path, self.session_id)

    def as_tuple(self) -> Tuple[str, str, str, int, float]:
        return (self.provenance, self.source_path, self.session_id, self.hop_index, self.t_read)


@dataclass(frozen=True)
class HopRecord:
    """One teed 50 ms step: a validated hop (ok) or an explicit gap marker."""

    header: HopHeader
    ok: bool
    reason: Optional[str]
    hop: Optional[np.ndarray]  # read-only float64 (800,), None on a gap
    error: Optional[str] = None
    gap_hop_start: Optional[int] = None  # TEE_OVERRUN: first lost hop_index
    gap_hop_end: Optional[int] = None  # TEE_OVERRUN: last lost hop_index
    hold: Optional[str] = None  # Stream A hold for this same hop

    def __post_init__(self) -> None:
        if self.ok and (self.hop is None or self.reason is not None):
            raise ValueError("an ok record carries a hop and no reason")
        if not self.ok and (self.hop is not None or self.reason is None):
            raise ValueError("a gap record carries a reason and no hop")

    @property
    def hop_index(self) -> int:
        return self.header.hop_index

    @property
    def is_gap(self) -> bool:
        return not self.ok


@dataclass(frozen=True)
class StreamARecord:
    """Stream A felt presence for one hop: header + the bank pattern (a copy)."""

    header: HopHeader
    ok: bool
    reason: Optional[str]
    pattern: Optional[Dict[str, Any]]


# ------------------------------------------------------------------ tee


class _Subscriber:
    def __init__(self, name: str, max_queue: int) -> None:
        self.name = name
        self.max_queue = int(max_queue)
        self.queue: Deque[HopRecord] = deque()
        # O(1) coalesced overrun tracking: only the first lost header and the
        # last lost hop_index are kept. The lost HopRecord (and its 800-sample
        # hop array) is dropped immediately, so a stalled subscriber costs
        # constant memory no matter how long it stalls.
        self.lost_first_header: Optional[HopHeader] = None
        self.lost_last_hop_index: Optional[int] = None
        self.overruns = 0
        self.lock = threading.Lock()


class HopSubscription:
    """Stream B's read handle. drain() never blocks the capture owner."""

    def __init__(self, tee: "HopTee", sub: _Subscriber) -> None:
        self._tee = tee
        self._sub = sub

    @property
    def name(self) -> str:
        return self._sub.name

    @property
    def overruns(self) -> int:
        return self._sub.overruns

    def drain(self) -> List[HopRecord]:
        """All queued records in hop order, then the TEE_OVERRUN gap marker if any.

        Lost records are always newer than every queued one (the queue only
        drops once full, and nothing is queued again until drain), so the one
        coalesced marker follows the queued records.
        """
        sub = self._sub
        with sub.lock:
            queued = list(sub.queue)
            first = sub.lost_first_header
            last = sub.lost_last_hop_index
            sub.queue.clear()
            sub.lost_first_header = None
            sub.lost_last_hop_index = None
        out: List[HopRecord] = list(queued)
        if first is not None and last is not None:
            out.append(self._overrun_marker(first, last))
        return out

    @staticmethod
    def _overrun_marker(first: HopHeader, last_hop_index: int) -> HopRecord:
        n = last_hop_index - first.hop_index + 1
        return HopRecord(
            header=first,
            ok=False,
            reason=REASON_TEE_OVERRUN,
            hop=None,
            error=f"{n} teed record(s) not delivered: subscriber queue full",
            gap_hop_start=first.hop_index,
            gap_hop_end=last_hop_index,
        )

    def close(self) -> None:
        self._tee.unsubscribe(self)


class HopTee:
    """Fan-out of validated hops + gap markers from ONE capture owner to Stream B.

    publish_* are called only by the capture owner. They never block, never
    raise, and never touch Stream A.
    """

    def __init__(
        self,
        *,
        provenance: str,
        source_path: str,
        session_id: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        core.check_provenance(provenance, source_path)
        self.provenance = provenance
        self.source_path = source_path
        self.session_id = session_id or uuid.uuid4().hex
        self._clock = clock
        self._next_index = 0
        self._subs: List[_Subscriber] = []
        self._lock = threading.Lock()
        # Owner's own Stream A log (copies), bounded so a long live session cannot grow it forever.
        self.stream_a: Deque[StreamARecord] = deque(maxlen=STREAM_A_LOG_HOPS)
        self.publish_errors = 0

    def snapshot_stream_a(self) -> List[StreamARecord]:
        """A stable list copy of the Stream A log, safe while the owner publishes."""
        with self._lock:
            return list(self.stream_a)

    @property
    def next_hop_index(self) -> int:
        return self._next_index

    def subscribe(self, name: str = "stream_b", *, max_queue: int = DEFAULT_QUEUE_HOPS) -> HopSubscription:
        if max_queue < 1:
            raise ValueError(f"max_queue must be >= 1, got {max_queue}")
        sub = _Subscriber(name, max_queue)
        with self._lock:
            self._subs.append(sub)
        return HopSubscription(self, sub)

    def unsubscribe(self, handle: HopSubscription) -> None:
        with self._lock:
            self._subs = [s for s in self._subs if s is not handle._sub]

    def _header(self, hop_index: int) -> HopHeader:
        return HopHeader(
            provenance=self.provenance,
            source_path=self.source_path,
            session_id=self.session_id,
            hop_index=hop_index,
            t_read=float(self._clock()),
        )

    def _fan_out(self, rec: HopRecord) -> None:
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            try:
                with sub.lock:
                    if len(sub.queue) < sub.max_queue:
                        sub.queue.append(rec)
                    else:
                        if sub.lost_first_header is None:
                            sub.lost_first_header = rec.header
                        sub.lost_last_hop_index = rec.hop_index
                        sub.overruns += 1
                        # rec (and its hop array) is not retained.
            except Exception:
                self.publish_errors += 1

    def publish_hop(self, hop: Any, pattern: Optional[Mapping[str, Any]]) -> Optional[HopRecord]:
        """Fork one validated hop after Stream A ran on it. Never raises."""
        try:
            idx = self._next_index
            self._next_index += 1
            header = self._header(idx)
            rec = HopRecord(
                header=header, ok=True, reason=None, hop=_readonly_copy(hop),
                hold=(str(pattern["hold"]) if pattern is not None and pattern.get("hold") is not None else None),
            )
            a_rec = StreamARecord(
                header=header, ok=True, reason=None,
                pattern=copy.deepcopy(dict(pattern)) if pattern is not None else None,
            )
            with self._lock:
                self.stream_a.append(a_rec)
            self._fan_out(rec)
            return rec
        except Exception:
            self.publish_errors += 1
            return None

    def publish_gap(self, reason: Any, error: Optional[str] = None) -> Optional[HopRecord]:
        """Fork one faulted step as an explicit gap marker. Never raises."""
        try:
            idx = self._next_index
            self._next_index += 1
            header = self._header(idx)
            rec = HopRecord(
                header=header, ok=False, reason=_reason_str(reason) or REASON_INVALID_HOP,
                hop=None, error=error,
            )
            a_rec = StreamARecord(header=header, ok=False, reason=rec.reason, pattern=None)
            with self._lock:
                self.stream_a.append(a_rec)
            self._fan_out(rec)
            return rec
        except Exception:
            self.publish_errors += 1
            return None


# ------------------------------------------------------------------ virtual sim owner


class VirtualAuditorySimStepper:
    """Virtual-sim capture owner: the hop boundary matching the hardware adapter.

    Strictly provenance="virtual" (via VirtualAuditoryBank's own guard). Steps
    one 800-sample hop: Stream A = vab.tick_bank, then forks the same hop to the
    tee. A malformed hop faults Stream A not at all and is forked as a gap.
    Never rides AfferentBus.
    """

    def __init__(
        self,
        *,
        source_path: str = core.SOURCE_PATH_VIRTUAL,
        tee: Optional[HopTee] = None,
        session_id: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bank: Dict[str, Any] = vab.build_bank(source_path=source_path)
        self.provenance = core.PROVENANCE_VIRTUAL
        self.source_path = source_path
        self.tee = tee or HopTee(
            provenance=self.provenance, source_path=source_path,
            session_id=session_id, clock=clock,
        )
        if (self.tee.provenance, self.tee.source_path) != (self.provenance, source_path):
            raise ValueError("tee provenance/source_path must match the virtual sim owner")

    def step(self, hop: Any) -> Tuple[Optional[Dict[str, Any]], Optional[HopRecord]]:
        try:
            x = np.asarray(hop, dtype=np.float64)
            bad = None
            if x.ndim != 1 or len(x) != HOP:
                bad = f"hop must be mono with {HOP} samples, got {x.shape}"
            elif not np.all(np.isfinite(x)):
                bad = "hop contains non-finite samples"
        except Exception as e:
            x, bad = None, f"hop is not numeric: {e}"
        if bad is not None:
            return None, self.tee.publish_gap(REASON_INVALID_HOP, bad)
        pattern = vab.tick_bank(self.bank, x, provenance=core.PROVENANCE_VIRTUAL)
        return pattern, self.tee.publish_hop(x, pattern)


# ------------------------------------------------------------------ Stream B spans + join


@dataclass(frozen=True)
class SpeechSpan:
    """Stream B output: words (or their absence) attached to a true hop span."""

    provenance: str
    source_path: str
    session_id: str
    hop_start: int
    hop_end: int
    t_start: float
    t_end: float
    status: str
    text: Optional[str] = None
    fault_reason: Optional[str] = None

    def __post_init__(self) -> None:
        if self.status not in SPAN_STATUSES:
            raise ValueError(f"status must be one of {sorted(SPAN_STATUSES)}, got {self.status!r}")
        if self.hop_end < self.hop_start:
            raise ValueError("hop_end must be >= hop_start")
        if self.status == STATUS_WORDS and not self.text:
            raise ValueError("status 'words' requires text")
        if self.status != STATUS_WORDS and self.text:
            raise ValueError(f"status {self.status!r} carries no text")
        if self.status != STATUS_DECODER_FAULT and self.fault_reason is not None:
            raise ValueError(f"status {self.status!r} carries no fault_reason")

    @property
    def stream_key(self) -> Tuple[str, str, str]:
        return (self.provenance, self.source_path, self.session_id)


def _gap_bounds(rec: HopRecord) -> Tuple[int, int]:
    if rec.reason == REASON_TEE_OVERRUN and rec.gap_hop_start is not None:
        return int(rec.gap_hop_start), int(rec.gap_hop_end or rec.gap_hop_start)
    return rec.hop_index, rec.hop_index


def segment_stream_b(records: Sequence[HopRecord]) -> List[SpeechSpan]:
    """Split teed records into contiguous runs; any gap closes the run.

    Runs of ok hops become no_words spans (a decoder may later attach words to
    the same [hop_start..hop_end]); every gap becomes a gap_interrupted span.
    A run is also closed when hop_index or the stream key is discontinuous.
    """
    spans: List[SpeechSpan] = []
    run: List[HopRecord] = []

    def flush() -> None:
        if run:
            a, b = run[0], run[-1]
            spans.append(
                SpeechSpan(
                    provenance=a.header.provenance,
                    source_path=a.header.source_path,
                    session_id=a.header.session_id,
                    hop_start=a.hop_index,
                    hop_end=b.hop_index,
                    t_start=a.header.t_read,
                    t_end=b.header.t_read + HOP_S,
                    status=STATUS_NO_WORDS,
                )
            )
            run.clear()

    prev: Optional[HopRecord] = None
    for rec in records:
        if rec.is_gap:
            flush()
            g0, g1 = _gap_bounds(rec)
            spans.append(
                SpeechSpan(
                    provenance=rec.header.provenance,
                    source_path=rec.header.source_path,
                    session_id=rec.header.session_id,
                    hop_start=g0,
                    hop_end=g1,
                    t_start=rec.header.t_read,
                    t_end=rec.header.t_read + HOP_S * (g1 - g0 + 1),
                    status=STATUS_GAP_INTERRUPTED,
                )
            )
            prev = rec
            continue
        if run and prev is not None and (
            rec.hop_index != prev.hop_index + 1
            or rec.header.stream_key != prev.header.stream_key
        ):
            flush()
        run.append(rec)
        prev = rec
    flush()
    return spans


@dataclass(frozen=True)
class SideBySideJoin:
    """Stream A and Stream B for one span, side by side as peers."""

    framing: str
    span: SpeechSpan
    stream_a: Tuple[StreamARecord, ...]  # copies, in hop order
    missing_hops: Tuple[int, ...]  # span hops with no Stream A record supplied


def join_above_cord(
    span: SpeechSpan, stream_a: "Sequence[StreamARecord] | HopTee"
) -> SideBySideJoin:
    """Attach a Stream B span to Stream A's records for its true hop window.

    Matches on (provenance, source_path, session_id) and
    hop_start <= hop_index <= hop_end. Non-erasing: inputs are not mutated and
    Stream A records are copied. Neither stream weights or suppresses the other.
    stream_a may be a HopTee (read via its locked snapshot_stream_a()) or any
    iterable of StreamARecord.
    """
    records: Iterable[StreamARecord] = (
        stream_a.snapshot_stream_a() if isinstance(stream_a, HopTee) else stream_a
    )
    picked = [
        StreamARecord(
            header=r.header, ok=r.ok, reason=r.reason,
            pattern=copy.deepcopy(dict(r.pattern)) if r.pattern is not None else None,
        )
        for r in records
        if r.header.stream_key == span.stream_key
        and span.hop_start <= r.header.hop_index <= span.hop_end
    ]
    picked.sort(key=lambda r: r.header.hop_index)
    have = {r.header.hop_index for r in picked}
    missing = tuple(i for i in range(span.hop_start, span.hop_end + 1) if i not in have)
    return SideBySideJoin(
        framing=FRAMING_SIDE_BY_SIDE, span=span, stream_a=tuple(picked), missing_hops=missing
    )


__all__ = [
    "FRAMING_SIDE_BY_SIDE",
    "HopHeader",
    "HopRecord",
    "HopSubscription",
    "HopTee",
    "REASON_INVALID_HOP",
    "REASON_TEE_OVERRUN",
    "SideBySideJoin",
    "STATUS_DECODER_FAULT",
    "STATUS_GAP_INTERRUPTED",
    "STATUS_NO_WORDS",
    "STATUS_WORDS",
    "SpeechSpan",
    "StreamARecord",
    "VirtualAuditorySimStepper",
    "join_above_cord",
    "segment_stream_b",
]
