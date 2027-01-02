"""Stage 1 Voice Stream B: speech content runner, decoder seam, and label seams.

Implements H-q, H-r, and H-s (Crosstalk papers/2026-12-23-madwizard-stage1-stream-b-runner.md):
  - H-q: pluggable PhraseDecoder boundary outside auditory_bank_core.py.
    Default live engine is MoonshineBaseDecoder (moonshine-voice, on-Pi CPU,
    local ONNX Runtime (.ort) model files only — audio never leaves the device).
    Tests use ScriptedPhraseDecoder with no model download.
  - H-r: bounded utterance chunking without baking room-rest numbers.
    Any gap record (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, EAR_OPENED, or
    hop_index / stream_key discontinuity) is a hard flush boundary. Stream B
    never stitches PCM across a gap.
  - H-s: honest decoder failure and worker isolation. An exception, timeout,
    or missing decoder/model becomes STATUS_DECODER_FAULT ("words not reached"),
    never STATUS_NO_WORDS. Decoding runs off the capture thread so HopTee
    publishing and Stream A's 50 ms presence are never delayed.

Seams (label, never filter):
  - SoundIdentityClassifier + SoundIdentityRegistry: voice / music / named sound
    (never a generic "other"). Default NullSoundIdentityClassifier returns None
    until a real named-label classifier is wired; never fakes labels.
  - SpeakerSource: optional voice name per utterance. Default
    NoSpeakerRecognition returns None ("a voice said"). Never filters audio.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Protocol, Sequence

import numpy as np

from .auditory_hop_tee import (
    DEFAULT_QUEUE_HOPS,
    REASON_TEE_OVERRUN,
    SAMPLE_RATE,
    STATUS_DECODER_FAULT,
    STATUS_GAP_INTERRUPTED,
    STATUS_NO_WORDS,
    STATUS_WORDS,
    HopRecord,
    HopSubscription,
    HopTee,
    SpeechSpan,
)

# PLACEHOLDER: 10 s (200 hops) is a cap on a phrase. A phrase runs from sound
# onset to quiet and is cut only if it reaches this maximum.
# Bob, on a card in Eve's chat at 10:20 PM CT 2026-12-31:
# "Keep them, tune after the first live session".
# Default matches DEFAULT_QUEUE_HOPS (200 hops = 10.0 s at 50 ms/hop) so no
# arbitrary new number is invented.
# Kept as a placeholder for now; to be tuned after the first live session, per Bob (2026-12-31).
STREAM_B_MAX_CHUNK_HOPS: int = DEFAULT_QUEUE_HOPS

# PLACEHOLDER: maximum wall-clock seconds to wait for a single
# phrase decode before reporting STATUS_DECODER_FAULT.
# Kept as a placeholder for now; to be tuned after the first live session, per Bob (2026-12-31).
STREAM_B_DECODE_TIMEOUT_S: float = 5.0

# PLACEHOLDER: maximum queued chunks waiting for the Stream B
# worker thread. Bounded so a slow decoder cannot grow memory without limit.
# Kept as a placeholder for now; to be tuned after the first live session, per Bob (2026-12-31).
STREAM_B_WORKER_QUEUE_MAX: int = 16

# PLACEHOLDER: worker poll interval when draining the tee.
# Matches one 50 ms hop (same pacing as EARS_WITNESS_POLL_S).
# Kept as a placeholder for now; to be tuned after the first live session, per Bob (2026-12-31).
STREAM_B_POLL_S: float = 0.05

# Bound retained undelivered results; reuses the worker queue capacity.
STREAM_B_RESULTS_MAX: int = STREAM_B_WORKER_QUEUE_MAX

_LOG = logging.getLogger(__name__)

ENV_MOONSHINE_MODEL_DIR = "EMBODI_MOONSHINE_MODEL_DIR"
# moonshine-voice 0.1.6, ModelArch.BASE (non-streaming).
MOONSHINE_BASE_REQUIRED_FILES = (
    "encoder_model.ort",
    "decoder_model_merged.ort",
    "tokenizer.bin",
)

SOUND_CATEGORIES = frozenset({"voice", "music", "sound"})


class DecoderUnavailableError(RuntimeError):
    """Raised when an optional ASR engine or local model is not installed/present."""


# ------------------------------------------------------------------ H-q seam


class PhraseDecoder(Protocol):
    """Pluggable speech-to-text boundary (H-q). Kept strictly off the core."""

    name: str

    def decode(self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Optional[str]:
        """Decode contiguous 16 kHz mono float64 PCM.

        Returns None or empty/whitespace when the decoder ran cleanly and
        heard no words. Any failure must raise so Stream B reports
        STATUS_DECODER_FAULT instead of STATUS_NO_WORDS.
        """
        ...


class ScriptedPhraseDecoder:
    """Deterministic test/sim decoder (H-q): no network, no model weights."""

    name = "scripted"

    def __init__(
        self,
        responses: Optional[Sequence[Any]] = None,
        *,
        fn: Optional[Callable[[np.ndarray, int], Optional[str]]] = None,
    ) -> None:
        self._responses = list(responses) if responses is not None else []
        self._fn = fn
        self.calls: List[np.ndarray] = []

    def decode(self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Optional[str]:
        arr = np.asarray(pcm, dtype=np.float64).copy()
        self.calls.append(arr)
        if self._fn is not None:
            return self._fn(arr, sample_rate)
        if not self._responses:
            return None
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        if isinstance(nxt, type) and issubclass(nxt, BaseException):
            raise nxt("scripted decoder fault")
        return nxt


def moonshine_model_ready(model_dir: Optional[str | Path]) -> bool:
    """True only when moonshine-voice is importable and every required local model file exists."""
    if not model_dir:
        return False
    p = Path(model_dir)
    if not p.is_dir():
        return False
    if not all((p / f).is_file() for f in MOONSHINE_BASE_REQUIRED_FILES):
        return False
    try:
        import moonshine_voice  # noqa: F401
    except Exception:
        return False
    return True


class MoonshineBaseDecoder:
    """On-Pi Moonshine Base decoder via optional moonshine-voice (C++ ONNX Runtime).

    Audio never leaves the device and this decoder never downloads files.
    Requires a local directory containing Moonshine Base ONNX Runtime files
    (encoder_model.ort, decoder_model_merged.ort, tokenizer.bin).
    The English Base files for moonshine-voice 0.1.6 are published at
    https://huggingface.co/moonshine-ai/moonshine-voice-assets/tree/0bf2f2e5aff22e6fbba4300b00a4e00bbc4f8aae/model/base-en/quantized/base-en
    """

    name = "moonshine_base"

    def __init__(self, model_dir: Optional[str | Path] = None) -> None:
        raw = model_dir if model_dir is not None else os.environ.get(ENV_MOONSHINE_MODEL_DIR)
        self.model_dir: Optional[Path] = Path(raw) if raw else None
        self._transcriber: Any = None
        self._lock = threading.Lock()

    def _ensure_loaded(self) -> Any:
        with self._lock:
            if self._transcriber is not None:
                return self._transcriber
            try:
                from moonshine_voice import ModelArch, Transcriber  # type: ignore
            except Exception as exc:
                raise DecoderUnavailableError(
                    f"moonshine-voice optional dependency not installed: {exc}"
                ) from exc
            if self.model_dir is None or not self.model_dir.is_dir():
                raise DecoderUnavailableError(
                    "Moonshine Base local model directory not configured or missing"
                )
            missing = [
                f for f in MOONSHINE_BASE_REQUIRED_FILES if not (self.model_dir / f).is_file()
            ]
            if missing:
                raise DecoderUnavailableError(
                    f"Moonshine Base model files missing in {self.model_dir}: {', '.join(missing)}"
                )
            self._transcriber = Transcriber(
                model_path=str(self.model_dir),
                model_arch=ModelArch.BASE,
            )
            return self._transcriber

    def decode(self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Optional[str]:
        if sample_rate != SAMPLE_RATE:
            raise ValueError(f"MoonshineBaseDecoder expects {SAMPLE_RATE} Hz, got {sample_rate}")
        transcriber = self._ensure_loaded()
        samples = np.asarray(pcm, dtype=np.float32).reshape(-1).tolist()
        if not samples:
            return None
        transcript = transcriber.transcribe_without_streaming(samples, sample_rate=sample_rate)
        lines = getattr(transcript, "lines", None) or []
        parts = [str(getattr(line, "text", "") or "").strip() for line in lines]
        joined = " ".join(p for p in parts if p).strip()
        return joined or None

    def close(self) -> None:
        with self._lock:
            tr = self._transcriber
            self._transcriber = None
        if tr is not None and hasattr(tr, "close"):
            try:
                tr.close()
            except Exception:
                pass


# ------------------------------------------------------------------ SoundIdentity seam


@dataclass(frozen=True)
class SoundLabel:
    """Named sound identity (label only, never filters audio).

    category is one of "voice", "music", or "sound".
    name is the concrete name (e.g. "voice", "music", "kettle", "rain"),
    never a generic "other".
    """

    category: str
    name: str
    source: str
    confidence: Optional[float] = None

    def __post_init__(self) -> None:
        if self.category not in SOUND_CATEGORIES:
            raise ValueError(
                f"category must be one of {sorted(SOUND_CATEGORIES)}, got {self.category!r}"
            )
        cleaned = (self.name or "").strip()
        if not cleaned or cleaned.lower() == "other":
            raise ValueError("SoundLabel.name must be a concrete name, never empty or 'other'")

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "category": self.category,
            "name": self.name,
            "source": self.source,
        }
        if self.confidence is not None:
            out["confidence"] = float(self.confidence)
        return out


class SoundIdentityClassifier(Protocol):
    """Seam for naming sounds (voice, music, or concrete sound names).

    Labels only; never filters or drops audio.
    """

    name: str

    def classify(self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Optional[SoundLabel]:
        ...


class NullSoundIdentityClassifier:
    """Default when no named-label classifier is wired. Never fakes a label."""

    name = "none"

    def classify(self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Optional[SoundLabel]:
        return None


class SoundIdentityRegistry:
    """Registry of known sound names the mind can later extend with learned names.

    Does not implement a learning algorithm; stores named entries only.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, Dict[str, Any]] = {}

    def register(
        self,
        name: str,
        category: str = "sound",
        *,
        source: str = "mind",
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        cleaned = (name or "").strip()
        if not cleaned or cleaned.lower() == "other":
            raise ValueError("sound name must be concrete, never empty or 'other'")
        if category not in SOUND_CATEGORIES:
            raise ValueError(
                f"category must be one of {sorted(SOUND_CATEGORIES)}, got {category!r}"
            )
        entry = {
            "name": cleaned,
            "category": category,
            "source": str(source or "mind"),
            "note": str(note).strip() if note else None,
        }
        with self._lock:
            self._entries[cleaned.lower()] = dict(entry)
        return entry

    def lookup(self, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip().lower()
        with self._lock:
            found = self._entries.get(key)
            return dict(found) if found is not None else None

    def list_names(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._entries.values()]


# ------------------------------------------------------------------ SpeakerSource seam


class SpeakerSource(Protocol):
    """Seam for optional voice recognition. Labels only; never filters audio."""

    name: str

    def identify_speaker(
        self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE
    ) -> Optional[str]:
        ...


class NoSpeakerRecognition:
    """Default: recognizes no voice; rendering uses 'a voice said'."""

    name = "none"

    def identify_speaker(
        self, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE
    ) -> Optional[str]:
        return None


# ------------------------------------------------------------------ Runner (H-r, H-s)


@dataclass(frozen=True)
class StreamBResult:
    """One Stream B output: a SpeechSpan plus optional non-filtering labels."""

    span: SpeechSpan
    speaker: Optional[str] = None
    sound_label: Optional[SoundLabel] = None
    gap_reason: Optional[str] = None
    sequence: Optional[int] = None  # first hop of the closed item's hop range
    quiet_hops: Optional[int] = None  # cumulative Stream A quiet hops in this run
    conversation_break: bool = False  # this item ends the preceding conversation

    def to_dict(self) -> Dict[str, Any]:
        s = self.span
        out: Dict[str, Any] = {
            "modality": "auditory",
            "provenance": s.provenance,
            "source_path": s.source_path,
            "session_id": s.session_id,
            "hop_start": s.hop_start,
            "hop_end": s.hop_end,
            "t_start": s.t_start,
            "t_end": s.t_end,
            "status": s.status,
            "text": s.text,
            "fault_reason": s.fault_reason,
            "speaker": self.speaker,
            "sound_label": self.sound_label.to_dict() if self.sound_label is not None else None,
        }
        if self.gap_reason is not None:
            out["gap_reason"] = self.gap_reason
        if self.sequence is not None:
            out["sequence"] = self.sequence
        if self.quiet_hops is not None:
            out["quiet_hops"] = self.quiet_hops
        if self.conversation_break:
            out["conversation_break"] = True
        return out


EndOfPhrasePredicate = Callable[[Sequence[HopRecord]], bool]


def _default_end_of_phrase(_run: Sequence[HopRecord]) -> bool:
    return False


def _gap_bounds(rec: HopRecord) -> tuple[int, int]:
    if rec.reason == REASON_TEE_OVERRUN and rec.gap_hop_start is not None:
        return int(rec.gap_hop_start), int(rec.gap_hop_end or rec.gap_hop_start)
    return rec.hop_index, rec.hop_index


class _DecodeJob:
    def __init__(self, pcm: np.ndarray) -> None:
        self.pcm = pcm
        self.done = threading.Event()
        self.raw: Any = None
        self.error: Optional[BaseException] = None


class _PersistentDecodeWorker:
    """One decoder thread for the lifetime of a StreamBRunner.

    A timed-out call cannot be killed safely. Until it returns, every new
    request faults immediately instead of starting another thread.
    """

    def __init__(self, decoder: PhraseDecoder) -> None:
        self._decoder = decoder
        self._cond = threading.Condition()
        self._job: Optional[_DecodeJob] = None
        self._queued: Optional[_DecodeJob] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False

    def decode(
        self,
        pcm: np.ndarray,
        timeout: float,
        waiter: Callable[[threading.Event, float], bool],
    ) -> tuple[Optional[str], Optional[str]]:
        with self._cond:
            if self._closed:
                return None, "words not reached: decoder worker stopped"
            if self._job is not None:
                return None, "words not reached: decoder still busy with an earlier phrase"
            job = _DecodeJob(pcm)
            self._job = job
            self._queued = job
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="stream-b-decoder", daemon=True
                )
                self._thread.start()
            self._cond.notify_all()
        if not waiter(job.done, timeout):
            return None, f"words not reached: decoder timed out after {timeout:.2f}s"
        if job.error is not None:
            return None, f"decoder error: {job.error}"
        if job.raw is None:
            return None, None
        cleaned = str(job.raw).strip()
        return (cleaned or None), None

    def _run(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._queued is not None or self._closed)
                if self._queued is None:
                    return
                job = self._queued
                self._queued = None
            try:
                job.raw = self._decoder.decode(job.pcm, SAMPLE_RATE)
            except Exception as exc:
                job.error = exc
            finally:
                with self._cond:
                    self._job = None
                    job.done.set()
                    self._cond.notify_all()

    def wait_available(self, timeout: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._job is None, timeout)

    def close(self) -> bool:
        """Stop the worker. False means a decode call is still hung."""
        with self._cond:
            self._closed = True
            thread = self._thread
            busy = self._job is not None
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread() and not busy:
            thread.join(timeout=1.0)
        return thread is None or not thread.is_alive()


@dataclass
class _ClosedItem:
    """A chunk or gap closed in hop order."""

    sequence: int
    chunk: Optional[List[HopRecord]] = None
    result: Optional[StreamBResult] = None
    quiet_hops: int = 0
    leading_gap: Optional[StreamBResult] = None
    trailing_gap: Optional[StreamBResult] = None


class StreamBRunner:
    """Parallel Stream B consumer: drains a HopSubscription, chunks without
    stitching across gaps, decodes off the capture thread, and emits SpeechSpans.

    Supports both pull-driven step() and start()/stop() for live operation.
    Chunks and gaps share one ordered queue and are released in hop order.
    """

    def __init__(
        self,
        tee: HopTee,
        decoder: PhraseDecoder,
        *,
        end_of_phrase: Optional[EndOfPhrasePredicate] = None,
        max_chunk_hops: int = STREAM_B_MAX_CHUNK_HOPS,
        decode_timeout_s: float = STREAM_B_DECODE_TIMEOUT_S,
        worker_queue_max: int = STREAM_B_WORKER_QUEUE_MAX,
        poll_s: float = STREAM_B_POLL_S,
        sound_classifier: Optional[SoundIdentityClassifier] = None,
        speaker_source: Optional[SpeakerSource] = None,
        subscription_name: str = "stream_b_speech",
        max_queue: int = DEFAULT_QUEUE_HOPS,
        sink: Optional[Callable[["StreamBResult"], List[Any]]] = None,
        startup: Optional[Callable[[], None]] = None,
        shutdown: Optional[Callable[[], None]] = None,
    ) -> None:
        if max_chunk_hops < 1:
            raise ValueError(f"max_chunk_hops must be >= 1, got {max_chunk_hops}")
        if decode_timeout_s <= 0:
            raise ValueError(f"decode_timeout_s must be > 0, got {decode_timeout_s}")
        self._tee = tee
        self._decoder = decoder
        self._end_of_phrase = end_of_phrase or _default_end_of_phrase
        self._max_chunk_hops = int(max_chunk_hops)
        self._decode_timeout_s = float(decode_timeout_s)
        self._poll_s = float(poll_s)
        self._classifier: SoundIdentityClassifier = (
            sound_classifier if sound_classifier is not None else NullSoundIdentityClassifier()
        )
        self._speaker_source: SpeakerSource = (
            speaker_source if speaker_source is not None else NoSpeakerRecognition()
        )
        self._sub: HopSubscription = tee.subscribe(subscription_name, max_queue=max_queue)
        self._run: List[HopRecord] = []
        self._previous: Optional[HopRecord] = None
        self._quiet_hops = 0
        self._unknown_hold = False
        self._pending: Deque[Any] = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._queue_max = max(1, int(worker_queue_max))
        self._work = threading.Condition()
        self._ordered: Deque[_ClosedItem] = deque()
        self._active = False
        self._input_done = False
        self._drain_thread: Optional[threading.Thread] = None
        self._decode_thread: Optional[threading.Thread] = None
        self._decode_worker = _PersistentDecodeWorker(decoder)
        self._decode_wait: Callable[[threading.Event, float], bool] = (
            lambda done, timeout: done.wait(timeout)
        )
        self._sink = sink
        self._startup = startup
        self._shutdown = shutdown
        from . import auditory_bank_core as core

        self._present_holds = frozenset({core.HOLD_PRESENT, core.HOLD_PRESENT_AND_QUIET})
        self._quiet_holds = frozenset({core.HOLD_EMPTY, core.HOLD_LINGER})

    @property
    def subscription(self) -> HopSubscription:
        return self._sub

    def _decode_with_timeout(self, pcm: np.ndarray) -> tuple[Optional[str], Optional[str]]:
        return self._decode_worker.decode(pcm, self._decode_timeout_s, self._decode_wait)

    def _classify_safe(self, pcm: np.ndarray) -> Optional[SoundLabel]:
        try:
            return self._classifier.classify(pcm, SAMPLE_RATE)
        except Exception:
            return None

    def _identify_speaker_safe(self, pcm: np.ndarray) -> Optional[str]:
        try:
            name = self._speaker_source.identify_speaker(pcm, SAMPLE_RATE)
        except Exception:
            return None
        cleaned = str(name).strip() if name else ""
        return cleaned or None

    def _decode_run(self, chunk: List[HopRecord]) -> StreamBResult:
        a, b = chunk[0], chunk[-1]
        pcm = np.concatenate([r.hop for r in chunk if r.hop is not None]).astype(
            np.float64, copy=False
        )
        sound_label = self._classify_safe(pcm)
        text, fault = self._decode_with_timeout(pcm)
        if fault is not None:
            span = SpeechSpan(
                provenance=a.header.provenance,
                source_path=a.header.source_path,
                session_id=a.header.session_id,
                hop_start=a.hop_index,
                hop_end=b.hop_index,
                t_start=a.header.t_read,
                t_end=b.header.t_read,
                status=STATUS_DECODER_FAULT,
                text=None,
                fault_reason=fault,
            )
            return StreamBResult(span=span, speaker=None, sound_label=sound_label)
        if text:
            speaker = self._identify_speaker_safe(pcm)
            span = SpeechSpan(
                provenance=a.header.provenance,
                source_path=a.header.source_path,
                session_id=a.header.session_id,
                hop_start=a.hop_index,
                hop_end=b.hop_index,
                t_start=a.header.t_read,
                t_end=b.header.t_read,
                status=STATUS_WORDS,
                text=text,
            )
            return StreamBResult(span=span, speaker=speaker, sound_label=sound_label)
        span = SpeechSpan(
            provenance=a.header.provenance,
            source_path=a.header.source_path,
            session_id=a.header.session_id,
            hop_start=a.hop_index,
            hop_end=b.hop_index,
            t_start=a.header.t_read,
            t_end=b.header.t_read,
            status=STATUS_NO_WORDS,
            text=None,
        )
        return StreamBResult(span=span, speaker=None, sound_label=sound_label)

    def _span(
        self,
        first: HopRecord,
        last: HopRecord,
        status: str,
        *,
        reason: Optional[str] = None,
        bounds: Optional[tuple[int, int]] = None,
    ) -> SpeechSpan:
        lo = bounds[0] if bounds is not None else first.hop_index
        hi = bounds[1] if bounds is not None else last.hop_index
        return SpeechSpan(
            provenance=first.header.provenance,
            source_path=first.header.source_path,
            session_id=first.header.session_id,
            hop_start=lo,
            hop_end=hi,
            t_start=first.header.t_read,
            t_end=last.header.t_read,
            status=status,
            text=None,
            fault_reason=reason,
        )

    @staticmethod
    def _gap_span_merge(a: StreamBResult, b: StreamBResult) -> StreamBResult:
        end = b.span
        return replace(
            a,
            span=replace(
                a.span,
                hop_end=max(a.span.hop_end, end.hop_end),
                t_end=end.t_end,
            ),
        )

    def _buffer(self, values: List[Any]) -> None:
        with self._lock:
            for value in values:
                if len(self._pending) >= STREAM_B_RESULTS_MAX:
                    dropped = self._pending.popleft()
                    _LOG.warning("Stream B delivery buffer full; dropped the oldest undelivered item")
                    if self._sink is None and isinstance(dropped, StreamBResult):
                        if (
                            dropped.span.status == STATUS_GAP_INTERRUPTED
                            or dropped.conversation_break
                        ):
                            if self._pending:
                                self._pending[0] = replace(
                                    self._pending[0], conversation_break=True
                                )
                            elif isinstance(value, StreamBResult):
                                value = replace(value, conversation_break=True)
                self._pending.append(value)

    def _release(self, item: _ClosedItem) -> List[StreamBResult]:
        """Decode if needed, then write to the sink. Called in hop order."""
        out: List[StreamBResult] = []
        if item.leading_gap is not None:
            out.append(item.leading_gap)
        if item.chunk is not None:
            try:
                res = self._decode_run(item.chunk)
            except Exception as exc:
                _LOG.exception("Stream B decoding failed")
                res = StreamBResult(
                    span=self._span(
                        item.chunk[0], item.chunk[-1], STATUS_DECODER_FAULT,
                        reason=f"decoder error: {exc}",
                    )
                )
            res = replace(res, sequence=item.sequence, quiet_hops=item.quiet_hops)
            out.append(res)
        elif item.result is not None:
            out.append(item.result)
        if item.trailing_gap is not None:
            out.append(item.trailing_gap)

        for res in out:
            if self._sink is not None:
                try:
                    delivered = list(self._sink(res) or [])
                except Exception as exc:
                    _LOG.exception("Stream B memory write failed")
                    if (
                        res.span.status == STATUS_WORDS
                        and isinstance(res.span.text, str)
                        and res.span.text.strip()
                    ):
                        unstored = res.to_dict()
                        unstored["fault_reason"] = f"heard memory write failed: {exc}"
                        unstored["memory_written"] = False
                        unstored["conversation_break"] = True
                        unstored.pop("gap_reason", None)
                        delivered = [unstored]
                    else:
                        fault = replace(
                            res,
                            span=replace(
                                res.span,
                                status=STATUS_DECODER_FAULT,
                                text=None,
                                fault_reason=f"heard memory write failed: {exc}",
                            ),
                            gap_reason=None,
                            conversation_break=True,
                        )
                        delivered = [fault.to_dict()]
                self._buffer(delivered)
            elif res.span.status != STATUS_NO_WORDS:
                self._buffer([res])
        return out

    def _gap_result(
        self, rec: HopRecord, *, lo: Optional[int] = None, hi: Optional[int] = None
    ) -> StreamBResult:
        a, b = _gap_bounds(rec)
        if lo is not None:
            a = lo
        if hi is not None:
            b = hi
        return StreamBResult(
            span=self._span(rec, rec, STATUS_GAP_INTERRUPTED, bounds=(a, b)),
            gap_reason=rec.reason,
            sequence=a,
            quiet_hops=self._quiet_hops,
        )

    @staticmethod
    def _is_gap_item(item: _ClosedItem) -> bool:
        return (
            item.chunk is None
            and item.result is not None
            and item.result.span.status == STATUS_GAP_INTERRUPTED
        )

    def _item_fault(self, item: _ClosedItem, reason: str) -> StreamBResult:
        parts: List[SpeechSpan] = []
        if item.leading_gap is not None:
            parts.append(item.leading_gap.span)
        if item.chunk is not None:
            parts.append(self._span(item.chunk[0], item.chunk[-1], STATUS_DECODER_FAULT, reason=reason))
        elif item.result is not None:
            parts.append(item.result.span)
        if item.trailing_gap is not None:
            parts.append(item.trailing_gap.span)
        first, last = parts[0], parts[-1]
        same = first.stream_key == last.stream_key
        span = replace(
            first,
            hop_end=max(first.hop_end, last.hop_end) if same else first.hop_end,
            status=STATUS_DECODER_FAULT,
            text=None,
            fault_reason=reason,
        )
        return StreamBResult(
            span=span,
            sequence=span.hop_start,
            quiet_hops=item.quiet_hops,
            conversation_break=True,
        )

    def _enqueue_ordered(self, item: _ClosedItem) -> None:
        with self._work:
            audio = sum(1 for q in self._ordered if q.chunk is not None)
            if item.chunk is not None and audio >= self._queue_max:
                chunk = item.chunk
                item = replace(
                    item,
                    chunk=None,
                    result=StreamBResult(
                        span=self._span(
                            chunk[0], chunk[-1], STATUS_DECODER_FAULT,
                            reason="stream B worker queue full",
                        ),
                        sequence=item.sequence,
                        quiet_hops=item.quiet_hops,
                    ),
                )

            if len(self._ordered) >= self._queue_max:
                tail = self._ordered[-1]
                # Attach gaps to neighboring items without losing the boundary.
                if self._is_gap_item(item) and item.result is not None:
                    if self._is_gap_item(tail) and tail.trailing_gap is None and tail.result is not None:
                        if tail.result.span.stream_key == item.result.span.stream_key:
                            tail.result = self._gap_span_merge(tail.result, item.result)
                            return
                    elif tail.trailing_gap is None:
                        tail.trailing_gap = item.result
                        return
                    elif tail.trailing_gap is not None:
                        if tail.trailing_gap.span.stream_key == item.result.span.stream_key:
                            tail.trailing_gap = self._gap_span_merge(tail.trailing_gap, item.result)
                            return

                # Fold a queued gap-only item into the following item.
                for i in range(len(self._ordered) - 1):
                    a = self._ordered[i]
                    b = self._ordered[i + 1]
                    if (
                        self._is_gap_item(a)
                        and a.leading_gap is None
                        and a.trailing_gap is None
                        and b.leading_gap is None
                    ):
                        b.leading_gap = a.result
                        del self._ordered[i]
                        break
                else:
                    if (
                        self._is_gap_item(tail)
                        and tail.leading_gap is None
                        and tail.trailing_gap is None
                        and item.leading_gap is None
                    ):
                        item.leading_gap = tail.result
                        self._ordered.pop()

            if len(self._ordered) >= self._queue_max:
                # Last resort under sustained overload: collapse the tail into one
                # reported fault that also ends the conversation.
                tail = self._ordered.pop()
                reason = "words not reached: stream B worker queue overflow"
                _LOG.warning(reason)
                a = self._item_fault(tail, reason)
                b = self._item_fault(item, reason)
                merged = replace(
                    a,
                    span=replace(
                        a.span,
                        hop_end=(
                            max(a.span.hop_end, b.span.hop_end)
                            if a.span.stream_key == b.span.stream_key
                            else a.span.hop_end
                        ),
                    ),
                )
                item = _ClosedItem(sequence=merged.span.hop_start, result=merged)

            self._ordered.append(item)
            self._work.notify_all()

    def _submit(self, item: _ClosedItem, *, async_mode: bool) -> List[StreamBResult]:
        if async_mode:
            self._enqueue_ordered(item)
            return []
        return self._release(item)

    def _close_run(self, *, async_mode: bool) -> List[StreamBResult]:
        if not self._run:
            return []
        chunk = self._run
        self._run = []
        return self._submit(
            _ClosedItem(
                sequence=chunk[0].hop_index,
                chunk=chunk,
                quiet_hops=self._quiet_hops,
            ),
            async_mode=async_mode,
        )

    def _emit(self, res: StreamBResult, *, async_mode: bool) -> List[StreamBResult]:
        return self._submit(
            _ClosedItem(
                sequence=res.span.hop_start,
                result=res,
                quiet_hops=self._quiet_hops,
            ),
            async_mode=async_mode,
        )

    def _ingest_records(self, records: Sequence[HopRecord], *, async_mode: bool) -> List[StreamBResult]:
        emitted: List[StreamBResult] = []
        for rec in records:
            lo = _gap_bounds(rec)[0] if rec.is_gap else rec.hop_index
            prev = self._previous
            self._previous = rec
            if prev is not None:
                prev_end = _gap_bounds(prev)[1] if prev.is_gap else prev.hop_index
                if rec.header.stream_key != prev.header.stream_key:
                    emitted.extend(self._close_run(async_mode=async_mode))
                    gap = self._gap_result(
                        replace(prev, ok=False, reason="STREAM_CHANGED", hop=None),
                        lo=prev_end, hi=prev_end,
                    )
                    emitted.extend(self._emit(gap, async_mode=async_mode))
                elif lo != prev_end + 1:
                    emitted.extend(self._close_run(async_mode=async_mode))
                    start = min(prev_end + 1, lo) if lo > prev_end else lo
                    end = lo - 1 if lo > prev_end + 1 else start
                    marker = replace(
                        rec, ok=False, reason="STREAM_DISCONTINUITY", hop=None,
                        gap_hop_start=None, gap_hop_end=None,
                    )
                    gap = self._gap_result(marker, lo=start, hi=end)
                    emitted.extend(self._emit(gap, async_mode=async_mode))

            if rec.is_gap:
                # H-r: gap is a hard flush boundary. Never stitch across a gap.
                emitted.extend(self._close_run(async_mode=async_mode))
                emitted.extend(self._emit(self._gap_result(rec), async_mode=async_mode))
                self._unknown_hold = False
                continue

            if rec.hold in self._quiet_holds:
                self._unknown_hold = False
                emitted.extend(self._close_run(async_mode=async_mode))
                self._quiet_hops += 1
                continue

            if rec.hold not in self._present_holds:
                # H-r: a missing Stream A state is a gap. It ends the phrase and
                # splits the conversation, and it is not counted as quiet.
                emitted.extend(self._close_run(async_mode=async_mode))
                if not self._unknown_hold:
                    _LOG.warning("Stream B hop %s has no known Stream A state", rec.hop_index)
                    marker = replace(rec, ok=False, reason="STREAM_A_STATE_MISSING", hop=None)
                    emitted.extend(
                        self._emit(self._gap_result(marker), async_mode=async_mode)
                    )
                self._unknown_hold = True
                continue

            self._unknown_hold = False
            self._run.append(rec)
            if len(self._run) >= self._max_chunk_hops or self._end_of_phrase(self._run):
                emitted.extend(self._close_run(async_mode=async_mode))
        return emitted

    def step(self, *, flush: bool = False) -> List[StreamBResult]:
        """Pull-driven step for deterministic tests/sim."""
        records = self._sub.drain()
        emitted = self._ingest_records(records, async_mode=False)
        if flush and self._run:
            emitted.extend(self._close_run(async_mode=False))
        return emitted

    def start(self) -> None:
        if self._drain_thread is not None:
            return
        self._stop.clear()
        self._decode_thread = threading.Thread(
            target=self._decode_loop, name="stream-b-decode", daemon=True
        )
        self._drain_thread = threading.Thread(
            target=self._drain_loop, name="stream-b-drain", daemon=True
        )
        self._decode_thread.start()
        self._drain_thread.start()

    def _drain_loop(self) -> None:
        try:
            while not self._stop.is_set():
                records = self._sub.drain()
                if records:
                    self._ingest_safely(records)
                else:
                    self._stop.wait(self._poll_s)
            records = self._sub.drain()
            if records:
                self._ingest_safely(records)
            self._close_run(async_mode=True)
        except Exception:
            _LOG.exception("Stream B drain worker failed")
        finally:
            with self._work:
                self._input_done = True
                self._work.notify_all()

    def _ingest_safely(self, records: Sequence[HopRecord]) -> None:
        try:
            self._ingest_records(records, async_mode=True)
        except Exception as exc:
            _LOG.exception("Stream B could not process ear records")
            self._run = []
            rec = records[-1]
            self._emit(
                StreamBResult(
                    span=self._span(
                        rec, rec, STATUS_DECODER_FAULT,
                        reason=f"words not reached: Stream B processing failed: {exc}",
                    ),
                    sequence=rec.hop_index,
                    conversation_break=True,
                ),
                async_mode=True,
            )

    def _run_startup(self) -> None:
        startup = self._startup
        self._startup = None
        if startup is not None:
            try:
                startup()
            except Exception:
                _LOG.exception("Stream B memory startup failed")

    def _decode_loop(self) -> None:
        self._run_startup()
        with self._work:
            self._work.notify_all()
        while True:
            with self._work:
                self._active = False
                self._work.notify_all()
                self._work.wait_for(lambda: bool(self._ordered) or self._input_done)
                if not self._ordered:
                    return
                item = self._ordered.popleft()
                self._active = True
            try:
                self._release(item)
            except Exception:
                _LOG.exception("Stream B release failed")

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Wait until all closed items have been released to the sink."""
        with self._work:
            return self._work.wait_for(
                lambda: not self._ordered and not self._active, timeout
            )

    def stop(self) -> None:
        self._stop.set()
        if self._drain_thread is not None:
            self._drain_thread.join(timeout=5.0)
            self._drain_thread = None
        if self._decode_thread is not None:
            self._decode_thread.join(timeout=5.0)
            self._decode_thread = None
        self._sub.close()
        decoder_stopped = self._decode_worker.close()
        if self._shutdown is not None:
            try:
                self._shutdown()
            except Exception:
                _LOG.exception("Stream B memory shutdown failed")
            self._shutdown = None
        if decoder_stopped and hasattr(self._decoder, "close"):
            try:
                self._decoder.close()
            except Exception:
                _LOG.exception("Stream B decoder close failed")

    def take_pending_results(self) -> List[Any]:
        """Deliver-once drain of newly released Stream B results."""
        with self._lock:
            out = list(self._pending)
            self._pending.clear()
            return out


__all__ = [
    "DecoderUnavailableError",
    "ENV_MOONSHINE_MODEL_DIR",
    "MOONSHINE_BASE_REQUIRED_FILES",
    "MoonshineBaseDecoder",
    "NoSpeakerRecognition",
    "NullSoundIdentityClassifier",
    "PhraseDecoder",
    "SOUND_CATEGORIES",
    "STREAM_B_DECODE_TIMEOUT_S",
    "STREAM_B_MAX_CHUNK_HOPS",
    "STREAM_B_POLL_S",
    "STREAM_B_WORKER_QUEUE_MAX",
    "ScriptedPhraseDecoder",
    "SoundIdentityClassifier",
    "SoundIdentityRegistry",
    "SoundLabel",
    "SpeakerSource",
    "StreamBResult",
    "StreamBRunner",
    "moonshine_model_ready",
]
