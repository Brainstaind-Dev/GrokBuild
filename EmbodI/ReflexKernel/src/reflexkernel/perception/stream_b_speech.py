"""Stage 1 Voice Stream B: speech content runner, decoder seam, and label seams.

Implements H-q, H-r, and H-s (Crosstalk papers/2026-12-23-madwizard-stage1-stream-b-runner.md):
  - H-q: pluggable PhraseDecoder boundary outside auditory_bank_core.py.
    Default live engine is MoonshineBaseDecoder (moonshine-voice, on-Pi CPU,
    local ONNX model files only — audio never leaves the device).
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

import concurrent.futures
import os
import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence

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

# PLACEHOLDER: hard maximum contiguous ok hops per decoded chunk.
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

ENV_MOONSHINE_MODEL_DIR = "EMBODI_MOONSHINE_MODEL_DIR"
MOONSHINE_BASE_REQUIRED_FILES = (
    "encoder_model.onnx",
    "decoder_model_merged.onnx",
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
    """True only when moonshine-voice is importable and local ONNX files exist."""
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
    Requires a local directory containing Moonshine Base ONNX files
    (encoder_model.onnx, decoder_model_merged.onnx, tokenizer.bin).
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
        return out


EndOfPhrasePredicate = Callable[[Sequence[HopRecord]], bool]


def _default_end_of_phrase(_run: Sequence[HopRecord]) -> bool:
    return False


def _gap_bounds(rec: HopRecord) -> tuple[int, int]:
    if rec.reason == REASON_TEE_OVERRUN and rec.gap_hop_start is not None:
        return int(rec.gap_hop_start), int(rec.gap_hop_end or rec.gap_hop_start)
    return rec.hop_index, rec.hop_index


class StreamBRunner:
    """Parallel Stream B consumer: drains a HopSubscription, chunks without
    stitching across gaps, decodes off the capture thread, and emits SpeechSpans.

    Supports both pull-driven step() (deterministic, zero-sleep tests) and
    start()/stop() (worker thread for live operation).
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
        self._results: List[StreamBResult] = []
        self._pending: List[StreamBResult] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._chunk_queue: "queue.Queue[Optional[List[HopRecord]]]" = queue.Queue(
            maxsize=max(1, int(worker_queue_max))
        )
        self._drain_thread: Optional[threading.Thread] = None
        self._decode_thread: Optional[threading.Thread] = None

    @property
    def subscription(self) -> HopSubscription:
        return self._sub

    def _decode_with_timeout(self, pcm: np.ndarray) -> tuple[Optional[str], Optional[str]]:
        """Run decoder.decode with decode_timeout_s. Returns (text, fault_reason)."""
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(self._decoder.decode, pcm, SAMPLE_RATE)
        try:
            raw = fut.result(timeout=self._decode_timeout_s)
            ex.shutdown(wait=False)
        except concurrent.futures.TimeoutError:
            ex.shutdown(wait=False)
            return None, f"decoder timed out after {self._decode_timeout_s:.2f}s"
        except Exception as exc:
            ex.shutdown(wait=False)
            return None, f"decoder error: {exc}"
        if raw is None:
            return None, None
        cleaned = str(raw).strip()
        return (cleaned or None), None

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

    def _record_result(self, res: StreamBResult) -> None:
        with self._lock:
            self._results.append(res)
            self._pending.append(res)

    def _emit_gap(self, rec: HopRecord) -> StreamBResult:
        lo, hi = _gap_bounds(rec)
        span = SpeechSpan(
            provenance=rec.header.provenance,
            source_path=rec.header.source_path,
            session_id=rec.header.session_id,
            hop_start=lo,
            hop_end=hi,
            t_start=rec.header.t_read,
            t_end=rec.header.t_read,
            status=STATUS_GAP_INTERRUPTED,
            text=None,
        )
        res = StreamBResult(span=span, gap_reason=rec.reason)
        self._record_result(res)
        return res

    def _enqueue_or_decode(self, chunk: List[HopRecord], *, async_mode: bool) -> Optional[StreamBResult]:
        if not async_mode:
            res = self._decode_run(chunk)
            self._record_result(res)
            return res
        try:
            self._chunk_queue.put_nowait(chunk)
        except queue.Full:
            a, b = chunk[0], chunk[-1]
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
                fault_reason="stream B worker queue full",
            )
            self._record_result(StreamBResult(span=span))
        return None

    def _ingest_records(self, records: Sequence[HopRecord], *, async_mode: bool) -> List[StreamBResult]:
        emitted: List[StreamBResult] = []
        for rec in records:
            if rec.is_gap:
                # H-r: gap is a hard flush boundary. Never stitch across a gap.
                if self._run:
                    chunk = self._run
                    self._run = []
                    res = self._enqueue_or_decode(chunk, async_mode=async_mode)
                    if res is not None:
                        emitted.append(res)
                emitted.append(self._emit_gap(rec))
                continue

            if self._run:
                prev = self._run[-1]
                if (
                    rec.header.stream_key != prev.header.stream_key
                    or rec.hop_index != prev.hop_index + 1
                ):
                    chunk = self._run
                    self._run = []
                    res = self._enqueue_or_decode(chunk, async_mode=async_mode)
                    if res is not None:
                        emitted.append(res)

            self._run.append(rec)
            if len(self._run) >= self._max_chunk_hops or self._end_of_phrase(self._run):
                chunk = self._run
                self._run = []
                res = self._enqueue_or_decode(chunk, async_mode=async_mode)
                if res is not None:
                    emitted.append(res)
        return emitted

    def step(self, *, flush: bool = False) -> List[StreamBResult]:
        """Pull-driven step for deterministic tests/sim (no background threads)."""
        records = self._sub.drain()
        emitted = self._ingest_records(records, async_mode=False)
        if flush and self._run:
            chunk = self._run
            self._run = []
            res = self._decode_run(chunk)
            self._record_result(res)
            emitted.append(res)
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
        while not self._stop.is_set():
            records = self._sub.drain()
            if records:
                self._ingest_records(records, async_mode=True)
            else:
                self._stop.wait(self._poll_s)
        # Drain any remaining records on shutdown.
        records = self._sub.drain()
        if records:
            self._ingest_records(records, async_mode=True)
        if self._run:
            chunk = self._run
            self._run = []
            self._enqueue_or_decode(chunk, async_mode=True)

    def _decode_loop(self) -> None:
        while True:
            item = self._chunk_queue.get()
            if item is None:
                return
            res = self._decode_run(item)
            self._record_result(res)

    def stop(self) -> None:
        self._stop.set()
        if self._drain_thread is not None:
            self._drain_thread.join(timeout=5.0)
            self._drain_thread = None
        if self._decode_thread is not None:
            try:
                self._chunk_queue.put(None, timeout=1.0)
            except queue.Full:
                pass
            self._decode_thread.join(timeout=5.0)
            self._decode_thread = None
        self._sub.close()
        if hasattr(self._decoder, "close"):
            try:
                self._decoder.close()
            except Exception:
                pass

    def take_pending_results(self) -> List[StreamBResult]:
        """Deliver-once drain of newly decoded Stream B results."""
        with self._lock:
            out = list(self._pending)
            self._pending.clear()
            return out

    def snapshot_results(self) -> List[StreamBResult]:
        with self._lock:
            return list(self._results)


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
