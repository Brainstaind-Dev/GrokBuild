"""
HardwareSensor — Tick-Door seat.

A real Perception `Sensor` so one poll hits kernel.step.
Physical reader is optional; missing chip / missing bus → empty poll (fail_open).
Tests inject raw packets via `force_raw` (no board).
C1-record: a failed read is recorded honestly (`last_records`), never as a physical 0.0
Stimulus. Only NOT_CONNECTED is missing (NOT_REACHED, counted in polls_missed); a read error
or garbage is FAULT. The feel-cache path is unchanged (C1-feel waits on Q4).
Pad-Read (B): bind_backend(HardwareSensorReader); same poll updates feel-cache.
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..types import Modality, Residual, ResidualReason, ResidualState, RestStatus, Stimulus
from .base import Sensor
from .ceiling_sitting import CeilingSitting
from .extract_tier1 import extract_tier1, fsr_to_unit, is_non_number
from .rest_sitting import RestSitting, RestTexture


DEFAULT_FSR_SITES_4CH: Tuple[str, str, str, str] = (
    "torso_front",
    "torso_lower_front",
    "torso_upper_left_chest",
    "torso_upper_right_chest",
)

_SITE_LABELS: Dict[str, str] = {
    "torso_front": "the sternum",
    "torso_lower_front": "below the sternum",
    "torso_upper_left_chest": "the upper-left chest",
    "torso_upper_right_chest": "the upper-right chest",
}


class HardwareSensor(Sensor):
    name = "hardware"
    modality = Modality.TOUCH

    def __init__(self, config: Optional[dict | object] = None) -> None:
        super().__init__(config)
        c = (
            self.config
            if isinstance(self.config, dict)
            else (
                self.config.model_dump()
                if hasattr(self.config, "model_dump")
                else dict(self.config or {})
            )
        )
        self._fail_open = bool(c.get("fail_open", True))
        self._fsr_threshold = float(c.get("fsr_threshold", 0.0))
        self._afterglow_tau_s = float(c.get("afterglow_tau_s", 35.0))  # covers ~30s feel sample window
        raw_ch = c.get("fsr_channels", 1)
        self._fsr_channels = max(1, min(4, int(raw_ch if raw_ch is not None else 1)))
        raw_sites = c.get("fsr_sites")
        if isinstance(raw_sites, (list, tuple)) and raw_sites:
            sites = [str(s) for s in raw_sites[: self._fsr_channels]]
            while len(sites) < self._fsr_channels:
                sites.append(DEFAULT_FSR_SITES_4CH[len(sites)])
            self._fsr_sites: Tuple[str, ...] = tuple(sites)
        elif self._fsr_channels == 1:
            self._fsr_sites = ("torso_front",)
        else:
            self._fsr_sites = DEFAULT_FSR_SITES_4CH[: self._fsr_channels]

        # Channel-0 attributes preserved directly for 1-channel compatibility.
        self._afterglow = 0.0
        self._afterglow_ts: Optional[float] = None
        self._forced: Optional[Dict[str, Any]] = None
        self._forced_invalid = False  # force_raw got no usable channel-0 value (it pads 0.0 into _forced)
        self._forced_invalid_channels: List[bool] = [False, False, False, False]
        self._glow_basis: Optional[ResidualState] = None
        self._last_records: Tuple[Residual, ...] = ()
        self._records_fresh = False
        self._polls_missed = 0  # consecutive NOT_CONNECTED polls on channel 0
        self._rest: Optional[RestSitting] = None  # R150: None until a sitting is witnessed; never zero
        self._ceiling: Optional[CeilingSitting] = None  # H-b: None until a full press is witnessed; never a number

        # Per-channel state for multi-channel seats (0..3).
        self._afterglows: List[float] = [0.0, 0.0, 0.0, 0.0]
        self._afterglow_ts_list: List[Optional[float]] = [None, None, None, None]
        self._glow_bases: List[Optional[ResidualState]] = [None, None, None, None]
        self._polls_missed_list: List[int] = [0, 0, 0, 0]
        self._rests: Dict[int, Optional[RestSitting]] = {0: None, 1: None, 2: None, 3: None}
        self._ceilings: Dict[int, Optional[CeilingSitting]] = {0: None, 1: None, 2: None, 3: None}

        self._backend: Any = None
        self._map_owned = False
        # H-ag: sites held out on this seat. Each held-out lane records NOT_THERE /
        # NOT_ENUMERATED (not delivered) while its neighbors keep reading normally.
        self._held_out_sites: Tuple[str, ...] = ()
        self._feel_cache: Optional[Callable[[List[Any]], None]] = None
        force_fsr = c.get("force_fsr")
        if force_fsr is not None:
            self.force_raw({"fsr": [float(force_fsr), 0.0, 0.0, 0.0]})

    @property
    def fsr_channels(self) -> int:
        return self._fsr_channels

    @property
    def sites(self) -> Tuple[str, ...]:
        return self._fsr_sites

    @property
    def last_records(self) -> Tuple[Residual, ...]:
        """Per-channel records from the latest poll (seated channels; unseated CHANNEL_ABSENT)."""
        return self._last_records

    @property
    def rest_sitting(self) -> Optional[RestSitting]:
        return self._rest

    def rest_sitting_for(self, channel: int = 0) -> Optional[RestSitting]:
        ch = int(channel)
        return self._rest if ch == 0 else self._rests.get(ch)

    def set_rest_sitting(self, sitting: Optional[RestSitting], channel: int = 0) -> None:
        """R150: install a seat's witnessed empty sitting (None forgets it). Record only, never felt."""
        if sitting is not None and not isinstance(sitting, RestSitting):
            raise TypeError("set_rest_sitting takes a RestSitting from describe_sitting()")
        ch = int(channel)
        if ch not in (0, 1, 2, 3):
            raise ValueError(f"channel out of range: {ch}")
        self._rests[ch] = sitting
        if ch == 0:
            self._rest = sitting

    @property
    def ceiling_sitting(self) -> Optional[CeilingSitting]:
        return self._ceiling

    def ceiling_sitting_for(self, channel: int = 0) -> Optional[CeilingSitting]:
        ch = int(channel)
        return self._ceiling if ch == 0 else self._ceilings.get(ch)

    def set_ceiling_sitting(self, sitting: Optional[CeilingSitting], channel: int = 0) -> None:
        """H-b: install a seat's witnessed full press (None forgets it). Record only, never felt."""
        if sitting is not None and not isinstance(sitting, CeilingSitting):
            raise TypeError("set_ceiling_sitting takes a CeilingSitting from describe_full_press()")
        ch = int(channel)
        if ch not in (0, 1, 2, 3):
            raise ValueError(f"channel out of range: {ch}")
        self._ceilings[ch] = sitting
        if ch == 0:
            self._ceiling = sitting

    def take_records(self) -> Tuple[Residual, ...]:
        """Records from a poll not yet handed on; () when no poll ran since the last take."""
        if not self._records_fresh:
            return ()
        self._records_fresh = False
        return self._last_records

    def bind_backend(self, backend: Any) -> None:
        """Pad-Read: HardwareSensorReader (fake bus or live chip). Same read_all() shape as Virtual."""
        self._backend = backend

    def set_held_out_sites(self, sites: Optional[Sequence[str]]) -> None:
        """H-ag: mark body sites held out (per-site). Empty/None releases all."""
        self._held_out_sites = tuple(str(x) for x in (sites or []) if str(x).strip())

    @property
    def held_out_sites(self) -> Tuple[str, ...]:
        return self._held_out_sites

    def set_map_owned(self, owned: bool) -> None:
        """PR1: map owns this site. Gone must not resurrect force_raw as flesh."""
        self._map_owned = bool(owned)
        if self._map_owned:
            self._forced = None
            self._forced_invalid = False
            self._forced_invalid_channels = [False, False, False, False]

    def bind_feel_cache(self, setter: Callable[[List[Any]], None]) -> None:
        """Same poll writes feel-cache. No second Sensor. No twin."""
        self._feel_cache = setter

    def force_raw(self, raw: Optional[Mapping[str, Any]]) -> None:
        """Bench inject in unit [0, 1]. None clears. Out-of-range FSR saturates; never leaks raw."""
        if raw is None:
            self._forced = None
            self._forced_invalid = False
            self._forced_invalid_channels = [False, False, False, False]
            return
        d = dict(raw)
        fsr = d.get("fsr")
        self._forced_invalid = not (
            isinstance(fsr, (list, tuple)) and fsr and fsr_to_unit(fsr[0]) is not None
        ) or (isinstance(fsr, (list, tuple)) and bool(fsr) and is_non_number(fsr[0]))  # R154: +/-inf too
        inv_ch = [False, False, False, False]
        if isinstance(fsr, (list, tuple)):
            units: List[float] = []
            for idx in range(4):
                if idx < len(fsr):
                    x = fsr[idx]
                    u = fsr_to_unit(x)
                    if u is None or is_non_number(x):
                        inv_ch[idx] = True
                        units.append(0.0 if u is None else u)
                    else:
                        units.append(u)
                else:
                    inv_ch[idx] = idx < self._fsr_channels
                    units.append(0.0)
            d["fsr"] = units[:4]
        else:
            for idx in range(self._fsr_channels):
                inv_ch[idx] = True
        self._forced_invalid_channels = inv_ch
        self._forced = d

    def _read_raw(self) -> Optional[Dict[str, Any]]:
        return self._read_classified()[0]

    def _read_classified(self) -> Tuple[Optional[Dict[str, Any]], Optional[ResidualReason]]:
        """(packet, why_not). why_not names the failure when channel 0 did not answer."""
        if not self._map_owned and self._forced is not None:
            pkt = dict(self._forced)
            if self._fsr_channels > 1:
                pkt["fsr_invalid_channels"] = list(self._forced_invalid_channels)
                return pkt, None
            return pkt, (ResidualReason.INVALID_READING if self._forced_invalid else None)
        return self._read_backend_classified()

    def _read_backend(self) -> Optional[Dict[str, Any]]:
        return self._read_backend_classified()[0]

    def _read_backend_classified(self) -> Tuple[Optional[Dict[str, Any]], Optional[ResidualReason]]:
        if self._backend is None:
            return None, ResidualReason.NOT_ENUMERATED
        if hasattr(self._backend, "connected") and not self._backend.connected:
            return None, ResidualReason.NOT_CONNECTED
        try:
            if hasattr(self._backend, "read_all"):
                return dict(self._backend.read_all() or {}), None
        except Exception:
            if not self._fail_open:
                raise
            return None, ResidualReason.READ_ERROR
        return None, ResidualReason.NOT_CONNECTED  # bound, but nothing to read with

    def _advance_afterglow(self, fast: float, now: float) -> float:
        """Instant attack, exponential release. Same [0, 1] unit as Stimulus.value."""
        tau = max(1e-6, self._afterglow_tau_s)
        prev_ts = self._afterglow_ts
        self._afterglow_ts = now
        if fast >= self._afterglow:
            self._afterglow = fast
        elif prev_ts is not None:
            dt = max(0.0, now - prev_ts)
            self._afterglow *= math.exp(-dt / tau)
        if self._afterglow < 1e-3:
            self._afterglow = 0.0
        self._afterglows[0] = self._afterglow
        self._afterglow_ts_list[0] = self._afterglow_ts
        return self._afterglow

    def _advance_afterglow_ch(self, channel: int, fast: float, now: float) -> float:
        if channel == 0:
            return self._advance_afterglow(fast, now)
        tau = max(1e-6, self._afterglow_tau_s)
        prev_ts = self._afterglow_ts_list[channel]
        self._afterglow_ts_list[channel] = now
        glow = self._afterglows[channel]
        if fast >= glow:
            glow = fast
        elif prev_ts is not None:
            dt = max(0.0, now - prev_ts)
            glow *= math.exp(-dt / tau)
        if glow < 1e-3:
            glow = 0.0
        self._afterglows[channel] = glow
        return glow

    def poll(self) -> List[Stimulus]:
        if self._fsr_channels == 1:
            return self._poll_single()
        return self._poll_multi()

    def _poll_single(self) -> List[Stimulus]:
        try:
            raw, why = self._read_classified()
            now = time.perf_counter()
            fast = 0.0
            if raw:
                fsr = raw.get("fsr") or []
                if isinstance(fsr, (list, tuple)) and fsr:
                    u = fsr_to_unit(fsr[0])
                    fast = 0.0 if u is None else u
            glow = self._advance_afterglow(fast, now)
            if why is None:
                why = _channel0_fault(raw)
            if self._fsr_sites[0] in self._held_out_sites:
                why = ResidualReason.NOT_ENUMERATED
                fast = 0.0
                self._afterglow = 0.0
                glow = 0.0
                raw = None
            self._last_records = self._build_records(now, why, fast, glow, raw)
            if not raw and glow <= self._fsr_threshold:
                if self._feel_cache is not None:
                    self._feel_cache([])
                return []
            packet: Dict[str, Any] = dict(raw) if raw else {"fsr": [fast, 0.0, 0.0, 0.0]}
            fsr = list(packet.get("fsr") or [fast, 0.0, 0.0, 0.0])
            while len(fsr) < 4:
                fsr.append(0.0)
            fsr[0] = fast
            packet["fsr"] = fsr
            packet["afterglow"] = glow
            # C1-record: the packet above is fabricated when channel 0 did not answer.
            # It still feeds the felt path (unchanged); it never becomes a physical Stimulus.
            stims = (
                extract_tier1(packet, source=self.name, fsr_threshold=self._fsr_threshold)
                if why is None
                else []
            )
            if self._feel_cache is not None:
                self._feel_cache(_feel_from_raw(packet, threshold=self._fsr_threshold))
            return stims
        except Exception:
            if not self._fail_open:
                raise
            self._last_records = self._build_records(
                time.perf_counter(), ResidualReason.STAGE_ERROR, 0.0, self._afterglow
            )
            return []

    def _poll_multi(self) -> List[Stimulus]:
        try:
            raw, bus_why = self._read_classified()
            now = time.perf_counter()
            fsr_raw = raw.get("fsr") if isinstance(raw, Mapping) else None
            ch_whys: List[Optional[ResidualReason]] = []
            fasts: List[float] = []
            glows: List[float] = []

            for ch in range(self._fsr_channels):
                ch_why = bus_why if bus_why is not None else _channel_fault(raw, ch)
                held = self._fsr_sites[ch] in self._held_out_sites
                if held:
                    ch_why = ResidualReason.NOT_ENUMERATED  # held out: not delivered on its own lane
                ch_whys.append(ch_why)
                if ch_why is None and isinstance(fsr_raw, (list, tuple)) and ch < len(fsr_raw):
                    u = fsr_to_unit(fsr_raw[ch])
                    fast_ch = 0.0 if u is None else u
                else:
                    fast_ch = 0.0
                fasts.append(fast_ch)
                if held:
                    self._afterglows[ch] = 0.0  # a held-out pad does not linger as felt presence
                glows.append(self._advance_afterglow_ch(ch, fast_ch, now))

            self._last_records = self._build_records_multi(now, ch_whys, fasts, glows, raw)

            any_valid = any(w is None for w in ch_whys)
            any_glow = any(g > self._fsr_threshold for g in glows)
            if not any_valid and not any_glow:
                if self._feel_cache is not None:
                    self._feel_cache([])
                return []

            # C1-record: a faulted/unconnected channel never produces a physical Stimulus.
            stim_fsr: List[Any] = [None, None, None, None]
            stim_glows: List[Any] = [None, None, None, None]
            for ch in range(self._fsr_channels):
                if ch_whys[ch] is None:
                    stim_fsr[ch] = fasts[ch]
                    stim_glows[ch] = glows[ch]

            stim_packet: Dict[str, Any] = {
                "fsr": stim_fsr,
                "afterglow": stim_glows[0],
                "afterglows": stim_glows,
                "ts": float((raw or {}).get("ts") or now),
            }
            stims = extract_tier1(
                stim_packet,
                source=self.name,
                fsr_threshold=self._fsr_threshold,
                fsr_sites=self._fsr_sites,
            )
            if self._feel_cache is not None:
                self._feel_cache(
                    _feel_from_raw_multi(
                        fasts=fasts,
                        glows=glows,
                        whys=ch_whys,
                        sites=self._fsr_sites,
                        ts=float((raw or {}).get("ts") or now),
                        threshold=self._fsr_threshold,
                    )
                )
            return stims
        except Exception:
            if not self._fail_open:
                raise
            now = time.perf_counter()
            self._last_records = self._build_records_multi(
                now,
                [ResidualReason.STAGE_ERROR] * self._fsr_channels,
                [0.0] * self._fsr_channels,
                list(self._afterglows[: self._fsr_channels]),
                None,
            )
            return []

    def _build_records(
        self,
        now: float,
        why: Optional[ResidualReason],
        fast: float,
        glow: float,
        raw: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[Residual, ...]:
        """One record per channel. Channel 0 is the AIN0 seat; 1-3 are padding in the raw packet."""
        if why is None:
            state = ResidualState.PRESENT if fast > self._fsr_threshold else ResidualState.QUIET
            force: Optional[float] = fast
            if fast > 0.0 and glow == fast:
                self._glow_basis = state  # this answer (re)attacked the glow
        elif why is ResidualReason.NOT_ENUMERATED:
            state, force = ResidualState.NOT_THERE, None
        elif why is ResidualReason.NOT_CONNECTED:
            state, force = ResidualState.NOT_REACHED, None
        else:
            state, force = ResidualState.FAULT, None
        self._polls_missed = self._polls_missed + 1 if state is ResidualState.NOT_REACHED else 0
        self._polls_missed_list[0] = self._polls_missed
        if glow <= 0.0:
            self._glow_basis = None
        self._glow_bases[0] = self._glow_basis
        glow_out = glow if glow > 0.0 else None
        basis = None if glow_out is None else (state if why is not None else (self._glow_basis or state))
        counts = _whole(raw.get("raw_counts")) if (why is None and raw) else None
        word = _whole(raw.get("config_word")) if (why is None and raw) else None
        rest_status, departure = self._rest_view(counts, word, answered=why is None)
        clipped = self._clipped(counts, word, answered=why is None)
        ch0 = Residual(
            stage_id=self.name, channel=0, site=self._fsr_sites[0], state=state, reason=why,
            force=force, afterglow=glow_out, afterglow_basis=basis, t_read=now,
            polls_missed=self._polls_missed, raw_counts=counts, config_word=word,
            rest_status=rest_status, rest_departure=departure, clipped=clipped,
        )
        absent = tuple(
            Residual(
                stage_id=self.name, channel=i, site=None, state=ResidualState.NOT_THERE,
                reason=ResidualReason.CHANNEL_ABSENT, force=None, afterglow=None,
                afterglow_basis=None, t_read=now,
            )
            for i in (1, 2, 3)
        )
        self._records_fresh = True
        return (ch0,) + absent

    def _build_records_multi(
        self,
        now: float,
        whys: Sequence[Optional[ResidualReason]],
        fasts: Sequence[float],
        glows: Sequence[float],
        raw: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[Residual, ...]:
        raw_by_ch = raw.get("raw_counts_by_channel") if isinstance(raw, Mapping) else None
        cfg_by_ch = raw.get("config_words") if isinstance(raw, Mapping) else None
        recs: List[Residual] = []
        for ch in range(self._fsr_channels):
            why = whys[ch]
            fast = fasts[ch]
            glow = glows[ch]
            if why is None:
                state = ResidualState.PRESENT if fast > self._fsr_threshold else ResidualState.QUIET
                force: Optional[float] = fast
                if fast > 0.0 and glow == fast:
                    self._glow_bases[ch] = state
            elif why is ResidualReason.NOT_ENUMERATED:
                state, force = ResidualState.NOT_THERE, None
            elif why is ResidualReason.NOT_CONNECTED:
                state, force = ResidualState.NOT_REACHED, None
            else:
                state, force = ResidualState.FAULT, None

            self._polls_missed_list[ch] = (
                self._polls_missed_list[ch] + 1 if state is ResidualState.NOT_REACHED else 0
            )
            if glow <= 0.0:
                self._glow_bases[ch] = None
            if ch == 0:
                self._polls_missed = self._polls_missed_list[0]
                self._glow_basis = self._glow_bases[0]

            glow_out = glow if glow > 0.0 else None
            basis = (
                None
                if glow_out is None
                else (state if why is not None else (self._glow_bases[ch] or state))
            )

            counts: Optional[int] = None
            word: Optional[int] = None
            if why is None and raw is not None:
                if isinstance(raw_by_ch, (list, tuple)) and ch < len(raw_by_ch):
                    counts = _whole(raw_by_ch[ch])
                elif ch == 0:
                    counts = _whole(raw.get("raw_counts"))
                if isinstance(cfg_by_ch, (list, tuple)) and ch < len(cfg_by_ch):
                    word = _whole(cfg_by_ch[ch])
                elif ch == 0:
                    word = _whole(raw.get("config_word"))

            rest_status, departure = self._rest_view_for(ch, counts, word, answered=why is None)
            clipped = self._clipped_for(ch, counts, word, answered=why is None)
            recs.append(
                Residual(
                    stage_id=self.name,
                    channel=ch,
                    site=self._fsr_sites[ch],
                    state=state,
                    reason=why,
                    force=force,
                    afterglow=glow_out,
                    afterglow_basis=basis,
                    t_read=now,
                    polls_missed=self._polls_missed_list[ch],
                    raw_counts=counts,
                    config_word=word,
                    rest_status=rest_status,
                    rest_departure=departure,
                    clipped=clipped,
                )
            )

        for ch in range(self._fsr_channels, 4):
            recs.append(
                Residual(
                    stage_id=self.name,
                    channel=ch,
                    site=None,
                    state=ResidualState.NOT_THERE,
                    reason=ResidualReason.CHANNEL_ABSENT,
                    force=None,
                    afterglow=None,
                    afterglow_basis=None,
                    t_read=now,
                )
            )
        self._records_fresh = True
        return tuple(recs)

    def _rest_view(
        self, counts: Optional[int], word: Optional[int], *, answered: bool
    ) -> Tuple[RestStatus, Optional[float]]:
        return self._rest_view_for(0, counts, word, answered=answered)

    def _rest_view_for(
        self, channel: int, counts: Optional[int], word: Optional[int], *, answered: bool
    ) -> Tuple[RestStatus, Optional[float]]:
        rest = self.rest_sitting_for(channel)
        if rest is None:
            return RestStatus.UNWITNESSED, None
        if rest.texture is RestTexture.MISSING_UNKNOWN:
            return RestStatus.TEXTURE_MISSING_UNKNOWN, None
        if answered and word != rest.config_word:
            return RestStatus.CONFIG_MISMATCH, None
        if counts is None:
            return RestStatus.WITNESSED, None
        return RestStatus.WITNESSED, counts - rest.mean

    def _clipped(self, counts: Optional[int], word: Optional[int], *, answered: bool) -> bool:
        """H-b: True only for an answered read with a count, under the ceiling sitting's config word,
        at or above the seat's witnessed ceiling. "At or above, more unknown"; never a measured maximum."""
        return self._clipped_for(0, counts, word, answered=answered)

    def _clipped_for(
        self, channel: int, counts: Optional[int], word: Optional[int], *, answered: bool
    ) -> bool:
        top = self.ceiling_sitting_for(channel)
        if top is None or not answered or counts is None or word != top.config_word:
            return False
        return counts >= top.ceiling


def _whole(x: Any) -> Optional[int]:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def _channel0_fault(raw: Optional[Mapping[str, Any]]) -> Optional[ResidualReason]:
    """INVALID_READING when a packet came back but channel 0 carries nothing usable."""
    if not raw:
        return ResidualReason.INVALID_READING  # an empty answer is not a zero
    if raw.get("fsr_invalid"):
        return ResidualReason.INVALID_READING
    fsr = raw.get("fsr")
    if not isinstance(fsr, (list, tuple)) or not fsr or fsr_to_unit(fsr[0]) is None:
        return ResidualReason.INVALID_READING
    if is_non_number(fsr[0]):
        return ResidualReason.INVALID_READING  # R154: +/-inf is not a reading
    return None


def _channel_fault(raw: Optional[Mapping[str, Any]], channel: int) -> Optional[ResidualReason]:
    """Per-channel fault classification without letting a fault on one pad blank another."""
    if not raw:
        return ResidualReason.INVALID_READING
    errs = raw.get("fsr_errors")
    if isinstance(errs, (list, tuple)) and channel < len(errs) and errs[channel]:
        return ResidualReason.READ_ERROR
    inv = raw.get("fsr_invalid_channels")
    if isinstance(inv, (list, tuple)) and channel < len(inv) and inv[channel]:
        return ResidualReason.INVALID_READING
    if channel == 0 and raw.get("fsr_invalid"):
        return ResidualReason.INVALID_READING
    fsr = raw.get("fsr")
    if not isinstance(fsr, (list, tuple)) or channel >= len(fsr) or fsr_to_unit(fsr[channel]) is None:
        return ResidualReason.INVALID_READING
    if is_non_number(fsr[channel]):
        return ResidualReason.INVALID_READING
    return None


def _feel_from_raw(raw: Mapping[str, Any], *, threshold: float = 0.0) -> List[Any]:
    """Sternum / torso_front sensation from the same AIN0 poll. No second extract fork."""
    try:
        from ..abstraction.schema import Sensation, SensationCategory, TemporalQuality
    except Exception:
        return []
    fsr = raw.get("fsr") or []
    if not isinstance(fsr, (list, tuple)) or not fsr:
        return []
    fast = fsr_to_unit(fsr[0])
    if fast is None:
        fast = 0.0
    glow = fsr_to_unit(raw.get("afterglow"))
    if glow is None:
        glow = fast
    felt = max(fast, glow)
    if felt <= threshold:
        return []
    lingering = fast <= threshold < felt
    return [
        Sensation(
            description=(
                f"Afterglow at the sternum ({felt:.2f})."
                if lingering
                else f"Pressure at the sternum ({felt:.2f})."
            ),
            zone="torso_front",
            intensity=felt,
            category=SensationCategory.CONTACT_PRESSURE,
            temporal_quality=(
                TemporalQuality.LINGERING if lingering else TemporalQuality.SUSTAINED
            ),
            source_features=["fsr.0"],
            ts=float(raw.get("ts") or time.perf_counter()),
            confidence=felt,
        )
    ]


def _feel_from_raw_multi(
    *,
    fasts: Sequence[float],
    glows: Sequence[float],
    whys: Sequence[Optional[ResidualReason]],
    sites: Sequence[str],
    ts: float,
    threshold: float = 0.0,
) -> List[Any]:
    """Per-seat Sensation list from a multi-channel poll. Channel 0 preserves sternum phrasing."""
    try:
        from ..abstraction.schema import Sensation, SensationCategory, TemporalQuality
    except Exception:
        return []
    out: List[Any] = []
    for ch, site in enumerate(sites):
        fast = fasts[ch] if whys[ch] is None else 0.0
        glow = glows[ch]
        felt = max(fast, glow)
        if felt <= threshold:
            continue
        lingering = fast <= threshold < felt
        label = _SITE_LABELS.get(site, site.replace("_", " "))
        desc = (
            f"Afterglow at {label} ({felt:.2f})."
            if lingering
            else f"Pressure at {label} ({felt:.2f})."
        )
        out.append(
            Sensation(
                description=desc,
                zone=site,
                intensity=felt,
                category=SensationCategory.CONTACT_PRESSURE,
                temporal_quality=(
                    TemporalQuality.LINGERING if lingering else TemporalQuality.SUSTAINED
                ),
                source_features=[f"fsr.{ch}"],
                ts=ts,
                confidence=felt,
            )
        )
    return out


def physical_seat_active(kernel: Any) -> bool:
    """True when Tick-Door HardwareSensor is on the live registry."""
    perc = getattr(kernel, "perception", None)
    getter = getattr(perc, "get", None)
    if not callable(getter):
        return False
    try:
        return getter("hardware") is not None
    except Exception:
        return False


def merge_feel_cache(
    physical: List[Any],
    virtual: List[Any],
    max_count: int = 3,
    *,
    physical_seat: bool = False,
) -> List[Any]:
    """Physical Tick-Door / Pad-Read first; virtual fills remaining slots.

    When physical_seat is True, return only the physical sensations (empty when
    present@0 / gone / fail_open with no afterglow): never costume a live
    hardware seat with virtual warmth or ambient filler.
    Sim-only (no hardware seat) still uses virtual. No twin.
    """
    n = max(0, int(max_count))
    phys = list(physical or [])
    if physical_seat:
        # Live physical seat: only real wired senses reach feel(). Virtual theater
        # (synthetic ambient_temp/body_temp breeze, whole_body filler) never pads
        # the cache, whether the pads are quiet, pressed, or lingering.
        return phys[:n]
    merged: List[Any] = list(phys)
    for s in virtual or []:
        if len(merged) >= n:
            break
        merged.append(s)
    return merged[:n]


def physical_body_state(kernel: Any, detail_level: str = "normal") -> Dict[str, Any]:
    """Body summary for a live physical seat, built only from physical feel-cache sensations.

    Never carries virtual theater fields (environmental_temp, whole_body breeze).
    Empty sensations give an honest "none" contact with no dominant sensation.
    """
    raw = []
    if hasattr(kernel, "get_last_sensations"):
        raw = list(kernel.get_last_sensations() or [])
    items: List[Dict[str, Any]] = []
    for s in raw:
        if hasattr(s, "to_dict"):
            items.append(s.to_dict())
        elif isinstance(s, dict):
            items.append(dict(s))
    items = [d for d in items if any(str(f).startswith("fsr") for f in (d.get("source_features") or []))]

    def _f(d: Dict[str, Any], key: str) -> float:
        try:
            return float(d.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    out: Dict[str, Any] = {
        "arousal_estimate": 0.0,
        "valence_estimate": 0.0,
        "contact_state": "none",
        "dominant_sensation": None,
        "dominant_zone": None,
        "environmental_temp": None,
        "active_sensations": [],
        "detail_level": detail_level,
    }
    try:
        ctx = (kernel.get_state() or {}).get("context") or {}
        out["arousal_estimate"] = round(float(ctx.get("arousal", 0.0) or 0.0), 3)
        out["valence_estimate"] = round(float(ctx.get("valence", 0.0) or 0.0), 3)
    except Exception:
        pass
    if items:
        top = max(items, key=lambda d: _f(d, "intensity"))
        out["arousal_estimate"] = round(max(out["arousal_estimate"], max(_f(d, "arousal_contribution") for d in items)), 3)
        out["contact_state"] = "multiple" if len(items) > 1 else "light"
        out["dominant_sensation"] = top.get("description")
        out["dominant_zone"] = top.get("zone")
        out["active_sensations"] = [str(d.get("description") or "") for d in items[:3]]
    return out
