"""Live stereo ears on a separate auditory path, beside AfferentBus.

Opt-in via perception.live_auditory.enabled. The path owns one
ICS43434Stereo48kAdapter and steps it on its own thread, so the kernel tick
never waits on an I2S read. Hops stay on the adapter's auditory bank and
HopTee (source_path "hw:ics43434_stereo"). They are not Sensations and are
not written to AfferentBus or feel().

A missing or busy device is reported as status "absent". No virtual or
fixture audio is substituted.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .auditory_hop_tee import HopTee
from .ics43434_adapter import (
    ICS43434Stereo48kAdapter,
    SOURCE_PATH_STEREO,
    resolve_live_ear_device,
)
from .auditory_bank_core import _db, _db_to_unit
import numpy as np

STATUS_OFF = "off"
STATUS_LISTENING = "listening"
STATUS_ABSENT = "absent"
STATUS_CLOSED = "closed"

REASON_EARS_ABSENT = "EARS_ABSENT"


@dataclass(frozen=True)
class LiveAuditoryStatus:
    state: str
    reason: Optional[str]
    source_path: str = SOURCE_PATH_STEREO
    device: Optional[int] = None


class LiveAuditoryPath:
    """One live stereo capture, stepped off the kernel tick."""

    def __init__(
        self,
        *,
        bus: Any = None,
        device: Optional[int] = None,
        resolve: Callable[[], tuple[Optional[int], Optional[str]]] = resolve_live_ear_device,
    ) -> None:
        self._bus = bus
        self._device = device
        self._resolve = resolve
        self._adapter: Optional[ICS43434Stereo48kAdapter] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.status = LiveAuditoryStatus(STATUS_OFF, None)
        self.absent_tee: Optional[HopTee] = None
        self.steps = 0
        self.hush_markers = 0
        self._mind_sub = None
        self._mind_items: list = []
        self._levels: list = []

    @property
    def adapter(self) -> Optional[ICS43434Stereo48kAdapter]:
        return self._adapter

    @property
    def hop_tee(self) -> Optional[HopTee]:
        if self._adapter is not None:
            return self._adapter.hop_tee
        return self.absent_tee

    def start(self) -> LiveAuditoryStatus:
        if self._thread is not None or self.status.state == STATUS_LISTENING:
            return self.status
        device = self._device
        if self._bus is None and device is None:
            device, why = self._resolve()
            if device is None:
                return self._absent(why or "live stereo ears absent")
        adapter = ICS43434Stereo48kAdapter(self._bus, device=device)
        # Subscribe before connect so the EAR_OPENED gap is not missed.
        self._mind_sub = adapter.hop_tee.subscribe("mind")
        if not adapter.connect():
            adapter.close()
            self._mind_sub = None
            return self._absent("live stereo input did not connect")
        self._adapter = adapter
        self._device = device
        self._stop.clear()
        self.status = LiveAuditoryStatus(STATUS_LISTENING, None, device=device)
        self._thread = threading.Thread(
            target=self._run, name="live-auditory-path", daemon=True
        )
        self._thread.start()
        _register(self)
        return self.status

    def _absent(self, why: str) -> LiveAuditoryStatus:
        self.absent_tee = HopTee(provenance="hardware", source_path=SOURCE_PATH_STEREO)
        self._mind_sub = self.absent_tee.subscribe("mind")
        self.absent_tee.publish_gap(REASON_EARS_ABSENT, why)
        self.status = LiveAuditoryStatus(STATUS_ABSENT, why, device=None)
        _register(self)
        return self.status

    def _run(self) -> None:
        adapter = self._adapter
        if adapter is None:
            return
        while not self._stop.is_set():
            try:
                step = adapter.step()
            except Exception as exc:
                with self._lock:
                    self.status = LiveAuditoryStatus(
                        STATUS_ABSENT, f"live stereo capture stopped: {exc}", device=self._device
                    )
                break
            hop = adapter.last_stereo_hop
            with self._lock:
                self.steps += 1
                if hop is not None and step.ok:
                    self._levels.append((_level(hop.left), _level(hop.right)))
                if step.marker is not None:
                    self.hush_markers += 1
            if not adapter.connected and not step.ok and step.marker is None:
                # A failed reconnect disconnects the adapter. Report that; do not invent audio.
                if step.reason is not None:
                    with self._lock:
                        self.status = LiveAuditoryStatus(
                            STATUS_ABSENT,
                            step.error or str(step.reason),
                            device=self._device,
                        )
                    break

    def stop(self) -> LiveAuditoryStatus:
        _register(None)
        self._stop.set()
        adapter = self._adapter
        if adapter is not None:
            adapter.close()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        self._thread = None
        if self.status.state != STATUS_ABSENT:
            self.status = LiveAuditoryStatus(STATUS_CLOSED, self.status.reason, device=self._device)
        elif adapter is not None:
            self.status = LiveAuditoryStatus(STATUS_CLOSED, self.status.reason, device=self._device)
        return self.status


    def drain_mind_items(self) -> list:
        """New auditory items since the last mind read. Labeled auditory, never touch.

        Felt hops carry Stream A hold and envelope, plus L and R hop levels.
        Gaps keep their reason (EAR_OPENED, READ_ERROR, EARS_ABSENT, TEE_OVERRUN).
        Only hardware provenance is returned.
        """
        sub = self._mind_sub
        tee = self.hop_tee
        if sub is None or tee is None:
            return []
        with self._lock:
            fresh = list(sub.drain())
            stream_a = list(tee.snapshot_stream_a())
            levels = list(self._levels)
        felt_level = {}
        felt_i = 0
        for rec in stream_a:
            if rec.ok:
                felt_level[int(rec.header.hop_index)] = levels[felt_i] if felt_i < len(levels) else None
                felt_i += 1
        by_index = {int(r.header.hop_index): r for r in stream_a}
        out = []
        for rec in fresh:
            if rec.header.provenance != "hardware":
                continue
            idx = int(rec.header.hop_index)
            a = by_index.get(idx)
            reason = rec.reason
            if reason is not None and not isinstance(reason, str):
                reason = getattr(reason, "name", str(reason))
            item = {
                "modality": "auditory",
                "source_path": rec.header.source_path,
                "provenance": rec.header.provenance,
                "hop_index": idx,
            }
            gap = bool(rec.is_gap) or (a is not None and not a.ok)
            if gap:
                if a is not None and a.reason is not None and not rec.is_gap:
                    reason = a.reason if isinstance(a.reason, str) else getattr(a.reason, "name", str(a.reason))
                item.update({
                    "kind": "gap",
                    "reason": reason,
                    "error": rec.error,
                    "hold": None,
                    "envelope": None,
                    "left_envelope": None,
                    "right_envelope": None,
                })
            else:
                pattern = a.pattern if a is not None else None
                lr = felt_level.get(idx)
                item.update({
                    "kind": "hop",
                    "reason": None,
                    "hold": None if pattern is None else pattern.get("hold"),
                    "envelope": None if pattern is None else pattern.get("envelope"),
                    "left_envelope": None if lr is None else lr[0],
                    "right_envelope": None if lr is None else lr[1],
                })
            out.append(item)
        return out


def _level(samples) -> Optional[float]:
    """Hop RMS on the bank envelope scale (existing _db / _db_to_unit). Not a new threshold."""
    x = np.asarray(samples, dtype=np.float64)
    if x.size == 0:
        return None
    return float(_db_to_unit(_db(float(np.mean(x * x)))))


_ACTIVE: Optional["LiveAuditoryPath"] = None
_ACTIVE_LOCK = threading.Lock()


def active_live_auditory_path() -> Optional["LiveAuditoryPath"]:
    with _ACTIVE_LOCK:
        return _ACTIVE


def _register(path: Optional["LiveAuditoryPath"]) -> None:
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE = path

