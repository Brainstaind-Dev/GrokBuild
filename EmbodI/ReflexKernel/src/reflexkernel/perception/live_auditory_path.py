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
        if not adapter.connect():
            adapter.close()
            return self._absent("live stereo input did not connect")
        self._adapter = adapter
        self._device = device
        self._stop.clear()
        self.status = LiveAuditoryStatus(STATUS_LISTENING, None, device=device)
        self._thread = threading.Thread(
            target=self._run, name="live-auditory-path", daemon=True
        )
        self._thread.start()
        return self.status

    def _absent(self, why: str) -> LiveAuditoryStatus:
        self.absent_tee = HopTee(provenance="hardware", source_path=SOURCE_PATH_STEREO)
        self.absent_tee.publish_gap(REASON_EARS_ABSENT, why)
        self.status = LiveAuditoryStatus(STATUS_ABSENT, why, device=None)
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
            with self._lock:
                self.steps += 1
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
