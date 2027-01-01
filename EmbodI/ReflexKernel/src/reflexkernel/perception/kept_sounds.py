"""Mind-chosen kept sounds: in-memory pre-roll buffer + local disk moment & clip.

When the mind chooses to keep a sound it heard (keep_sound), this saves both:
  (a) the MOMENT: UTC time, heard-line states across the clip window, onset/stop
      edges, presence state, gap list, compact envelope series, and the mind's
      optional note; and
  (b) the CLIP: the bounded in-memory pre-roll buffer of 48 kHz stereo PCM
      (from ICS43434Stereo48kAdapter, before decimation and mono mix) written as
      a local WAV under logs/kept_sounds/<UTC>_<id>.wav with a .wav.sha256 and
      a .json sidecar holding the moment.

Nothing is written to disk unless the mind calls keep_sound. Kept sounds stay
on the local device and are never uploaded or sent anywhere.

This is separate from the ears witness (logs/bench/ears_<UTC>.jsonl), which
still keeps no audio samples.

Gaps (READ_ERROR, EARS_ABSENT, TEE_OVERRUN, ...) are recorded as gaps in the
moment metadata with their frame offset and are never filled with silence or
stitched over.

A later Stream B decoder could read words from kept WAV clips without changing
this storage format.
"""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import threading
import uuid
import wave
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from .ics43434_adapter import STEREO_BUS_RATE

# PLACEHOLDER, for Bob to set: pre-roll audio buffer length in seconds.
# In-memory only; never written to disk unless the mind calls keep_sound.
KEPT_SOUND_CLIP_S: float = 10.0

# PLACEHOLDER, for Bob to set: maximum number of kept sounds on disk.
# When reached, keep_sound refuses with a clear message; nothing is ever
# auto-deleted. Bob decides deletion.
KEPT_SOUND_MAX_ITEMS: int = 50

# One hop on the audio path timeline: 800 samples at 16 kHz = 50 ms.
HOP_SECONDS: float = 0.05

CLIP_SAMPLE_RATE: int = STEREO_BUS_RATE  # 48000 Hz stereo before mono mix
CLIP_CHANNELS: int = 2
CLIP_SAMPLE_WIDTH: int = 2  # 16-bit signed little-endian PCM (<i2)
CLIP_AUDIO_SOURCE: str = "ics43434_stereo_48k_dc_blocked"

ENV_KEPT_SOUNDS_DIR = "EMBODI_KEPT_SOUNDS_DIR"

_REPO = Path(__file__).resolve().parents[5]

# Serializes the cap check and the writes of every keep_sound call.
_KEEP_LOCK = threading.Lock()


def default_kept_sounds_dir() -> Path:
    env = os.environ.get(ENV_KEPT_SOUNDS_DIR)
    return Path(env) if env else _REPO / "logs" / "kept_sounds"


class SoundPreRollBuffer:
    """Bounded in-memory rolling buffer of recent 48 kHz stereo PCM hops.

    Never writes to disk on its own. Never blocks the audio thread on I/O.
    """

    def __init__(
        self,
        *,
        clip_seconds: float = KEPT_SOUND_CLIP_S,
        sample_rate: int = CLIP_SAMPLE_RATE,
        channels: int = CLIP_CHANNELS,
    ) -> None:
        self.clip_seconds = float(clip_seconds)
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.max_hops = max(1, int(round(self.clip_seconds / HOP_SECONDS)))
        self._hops: Deque[Tuple[int, np.ndarray]] = deque(maxlen=self.max_hops)
        self._lock = threading.Lock()

    def append(self, hop_index: int, pcm_48k: np.ndarray) -> None:
        """Append one validated 50 ms hop of 48 kHz stereo int16 PCM. Never raises."""
        try:
            arr = np.ascontiguousarray(pcm_48k, dtype="<i2")
            if arr.ndim != 2 or arr.shape[1] != self.channels:
                return
            with self._lock:
                self._hops.append((int(hop_index), arr.copy()))
        except Exception:
            pass

    def snapshot(self) -> List[Tuple[int, np.ndarray]]:
        with self._lock:
            return [(idx, arr.copy()) for idx, arr in self._hops]

    def clear(self) -> None:
        with self._lock:
            self._hops.clear()


def _list_sidecars(target_dir: Path) -> List[Path]:
    if not target_dir.is_dir():
        return []
    return sorted(p for p in target_dir.glob("*.json") if p.is_file())


def _record_to_heard_item(rec: Any) -> Dict[str, Any]:
    idx = int(rec.header.hop_index)
    if not rec.ok:
        reason = rec.reason
        if reason is not None and not isinstance(reason, str):
            reason = getattr(reason, "name", str(reason))
        return {"kind": "gap", "reason": reason, "hop_index": idx}
    pattern = rec.pattern if isinstance(rec.pattern, dict) else {}
    return {"kind": "hop", "hold": pattern.get("hold"), "hop_index": idx}


def _summarize_moment(
    stream_a: List[Any],
    window_records: List[Any],
    first_hop: Optional[int],
) -> Tuple[List[str], List[Dict[str, Any]], str, bool, Optional[str]]:
    """Build heard_states, edges, presence_state using a fresh local HeardState.

    Never mutates the live global HeardState and never touches pending wake cues.
    """
    from SensoryCortex.heard import HeardState, _hold_class

    local = HeardState()
    if first_hop is not None:
        for rec in stream_a:
            if int(rec.header.hop_index) < first_hop:
                local.observe([_record_to_heard_item(rec)])

    heard_states: List[str] = []
    edges: List[Dict[str, Any]] = []
    for rec in window_records:
        item = _record_to_heard_item(rec)
        prev = local.last
        cls = _hold_class(item)
        if cls == "present" and prev in ("quiet", "opened"):
            edges.append({"edge": "onset", "hop_index": item["hop_index"]})
        elif cls == "quiet" and prev == "present":
            edges.append({"edge": "stop", "hop_index": item["hop_index"]})
        local.observe([item])
        line = local.heard_line()
        if line and (not heard_states or heard_states[-1] != line):
            heard_states.append(line)

    if local.last == "present":
        presence_state = "present"
    elif local.last == "gap":
        presence_state = "not_reached"
    elif local.presence_held:
        presence_state = "presence_held"
    else:
        presence_state = "none"

    return heard_states, edges, presence_state, bool(local.presence_held), local.heard_line()


def keep_sound(
    *,
    note: Optional[str] = None,
    path: Optional[Any] = None,
    keep_dir: Optional[Path] = None,
    max_items: Optional[int] = None,
) -> Dict[str, Any]:
    """Save the current pre-roll clip and its moment to local disk.

    Does not drain the live mind queue or take pending wake cues.
    Refuses without deleting when KEPT_SOUND_MAX_ITEMS is reached.
    """
    with _KEEP_LOCK:
        try:
            return _keep_sound(note=note, path=path, keep_dir=keep_dir, max_items=max_items)
        except FileExistsError as exc:
            return {"ok": False, "error": f"kept sound already exists; nothing was overwritten: {exc}"}
        except OSError as exc:
            return {"ok": False, "error": f"could not save kept sound: {exc}"}


def _keep_sound(
    *,
    note: Optional[str] = None,
    path: Optional[Any] = None,
    keep_dir: Optional[Path] = None,
    max_items: Optional[int] = None,
) -> Dict[str, Any]:
    target_dir = Path(keep_dir) if keep_dir is not None else default_kept_sounds_dir()
    cap = KEPT_SOUND_MAX_ITEMS if max_items is None else int(max_items)
    existing = _list_sidecars(target_dir)
    if len(existing) >= cap:
        return {
            "ok": False,
            "error": (
                f"kept sound cap reached ({len(existing)}/{cap}); "
                "nothing was deleted — Bob decides deletion"
            ),
            "count": len(existing),
            "max_items": cap,
        }

    if path is None:
        from .live_auditory_path import active_live_auditory_path

        ears = active_live_auditory_path()
    else:
        ears = path

    if ears is None:
        return {
            "ok": False,
            "error": "live ears are not running; no sound to keep",
        }

    state = getattr(getattr(ears, "status", None), "state", None)
    if state != "listening":
        return {
            "ok": False,
            "error": f"live ears are not listening ({state or 'unknown'}); no sound kept",
        }

    pre_roll = getattr(ears, "pre_roll", None)
    audio_hops: List[Tuple[int, np.ndarray]] = pre_roll.snapshot() if pre_roll is not None else []
    if not audio_hops:
        return {
            "ok": False,
            "error": "no recent audio in the pre-roll buffer; no sound kept",
        }
    audio_hops = sorted(audio_hops, key=lambda h: h[0])
    tee = getattr(ears, "hop_tee", None)
    stream_a = tee.snapshot_stream_a() if tee is not None else []

    first_hop: Optional[int] = audio_hops[0][0]
    window_records = [r for r in stream_a if int(r.header.hop_index) >= first_hop]

    pcm_by_hop = {idx: arr for idx, arr in audio_hops}
    records_by_hop = {int(r.header.hop_index): r for r in window_records}
    chunks: List[np.ndarray] = []
    gaps: List[Dict[str, Any]] = []
    unmatched_hops: List[Dict[str, Any]] = []
    hops_without_audio: List[Dict[str, Any]] = []
    envelope_series: List[Optional[float]] = []
    envelope_hop_indices: List[int] = []
    frame_cursor = 0

    for idx in sorted(set(pcm_by_hop) | set(records_by_hop)):
        rec = records_by_hop.get(idx)
        arr = pcm_by_hop.get(idx)
        envelope_hop_indices.append(idx)
        if rec is None:
            # Audio with no matching Stream A record: keep it in place and say so.
            unmatched_hops.append({"hop_index": idx, "after_frame": frame_cursor})
            chunks.append(arr)
            frame_cursor += int(arr.shape[0])
            envelope_series.append(None)
        elif rec.ok:
            if arr is not None:
                chunks.append(arr)
                frame_cursor += int(arr.shape[0])
            else:
                hops_without_audio.append({"hop_index": idx, "after_frame": frame_cursor})
            pat = rec.pattern if isinstance(rec.pattern, dict) else {}
            env = pat.get("envelope")
            envelope_series.append(round(float(env), 4) if env is not None else None)
        else:
            reason = rec.reason
            if reason is not None and not isinstance(reason, str):
                reason = getattr(reason, "name", str(reason))
            gaps.append(
                {
                    "hop_index": idx,
                    "reason": str(reason or "unknown"),
                    "after_frame": frame_cursor,
                }
            )
            envelope_series.append(None)

    if chunks:
        pcm = np.concatenate(chunks, axis=0)
    else:
        pcm = np.zeros((0, CLIP_CHANNELS), dtype="<i2")

    heard_states, edges, presence_state, presence_held, heard_line = _summarize_moment(
        stream_a, window_records, first_hop
    )

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    utc_iso = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    sound_id = uuid.uuid4().hex[:8]
    stem = f"{stamp}_{sound_id}"

    if note is not None:
        try:
            str(note).strip().encode("utf-8")
        except UnicodeEncodeError:
            return {
                "ok": False,
                "error": "kept sound note cannot be encoded as UTF-8; no sound kept",
            }

    target_dir.mkdir(parents=True, exist_ok=True)
    wav_path = target_dir / f"{stem}.wav"
    sha_path = target_dir / f"{stem}.wav.sha256"
    json_path = target_dir / f"{stem}.json"

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CLIP_CHANNELS)
        wf.setsampwidth(CLIP_SAMPLE_WIDTH)
        wf.setframerate(CLIP_SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    wav_bytes = buf.getvalue()
    sha256 = hashlib.sha256(wav_bytes).hexdigest()

    clean_note = str(note).strip() if note is not None and str(note).strip() else None
    duration_s = round(float(pcm.shape[0]) / float(CLIP_SAMPLE_RATE), 4)
    record: Dict[str, Any] = {
        "id": sound_id,
        "utc": utc_iso,
        "note": clean_note,
        "heard_states": heard_states,
        "edges": edges,
        "presence_state": presence_state,
        "presence_held": presence_held,
        "heard_line": heard_line,
        "gaps": gaps,
        "unmatched_hops": unmatched_hops,
        "hops_without_audio": hops_without_audio,
        "envelope_series": envelope_series,
        "envelope_hop_indices": envelope_hop_indices,
        "clip": {
            "id": sound_id,
            "filename": wav_path.name,
            "path": str(wav_path),
            "sha256": sha256,
            "sha256_path": str(sha_path),
            "sample_rate": CLIP_SAMPLE_RATE,
            "channels": CLIP_CHANNELS,
            "sample_width_bytes": CLIP_SAMPLE_WIDTH,
            "frames": int(pcm.shape[0]),
            "duration_s": duration_s,
            "audio_source": CLIP_AUDIO_SOURCE,
        },
    }

    files = [
        (wav_path, wav_bytes),
        (sha_path, f"{sha256}  {wav_path.name}\n".encode("utf-8")),
        (json_path, (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")),
    ]
    _write_kept_files(files)
    return {"ok": True, "kept": record}


def _fsync_directory(directory: Path) -> None:
    """Persist directory entries where the platform supports directory syncing."""
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
    finally:
        os.close(fd)


def _write_kept_files(files: List[Tuple[Path, bytes]]) -> None:
    """Publish complete kept sounds without overwriting; remove only our own files on failure."""
    owned: List[Path] = []
    temps: List[Path] = []
    staged: List[Tuple[Path, Path]] = []
    try:
        for final, data in files:
            temp = final.with_name(f".{final.name}.{uuid.uuid4().hex}.tmp")
            with open(temp, "xb") as fp:
                temps.append(temp)
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
            staged.append((temp, final))
        for temp, final in staged:
            # Hard links expose only complete files and fail if the final name exists.
            os.link(temp, final)
            owned.append(final)
            temp.unlink()
            temps.remove(temp)
        if files:
            _fsync_directory(files[0][0].parent)
    except BaseException:
        for leftover in temps + owned:
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def recall_sound(
    *,
    sound_id: Optional[str] = None,
    keep_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """List kept sounds or return one kept sound's moment and clip metadata.

    Reads only from local disk. Never drains the live ear queue, never takes
    pending wake cues, and never stamps a live heard line onto a kept record.
    """
    target_dir = Path(keep_dir) if keep_dir is not None else default_kept_sounds_dir()
    sidecars = _list_sidecars(target_dir)
    records: List[Dict[str, Any]] = []
    for p in sidecars:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                records.append(data)
        except Exception:
            continue

    wanted = str(sound_id).strip() if sound_id is not None else ""
    if wanted:
        for rec in records:
            if rec.get("id") == wanted:
                return {"ok": True, "sound": rec}
        return {"ok": False, "error": f"kept sound not found: {wanted}"}

    summaries = []
    for rec in records:
        clip = rec.get("clip") if isinstance(rec.get("clip"), dict) else {}
        summaries.append(
            {
                "id": rec.get("id"),
                "utc": rec.get("utc"),
                "note": rec.get("note"),
                "heard_states": rec.get("heard_states") or [],
                "presence_state": rec.get("presence_state"),
                "gaps_count": len(rec.get("gaps") or []),
                "duration_s": clip.get("duration_s"),
                "sample_rate": clip.get("sample_rate"),
                "channels": clip.get("channels"),
                "path": clip.get("path"),
                "sha256": clip.get("sha256"),
            }
        )
    return {
        "ok": True,
        "count": len(summaries),
        "max_items": KEPT_SOUND_MAX_ITEMS,
        "items": summaries,
    }
