"""Naming-room pen. Confirm, override, park. Diagnostics only.

Same map fields as the yaml pen. Fixture ids are not a live chip.
This module does not read or write feel.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from reflexkernel.perception.afferent_bus import MapEntry, load_organ_map

TICK_STUB = "hardware_pad"
TICK_ORGANS = frozenset({"touch", "proprio"})
REJECT_ON_TICK = frozenset({"sight", "hearing"})
_FEEL_KEYS = frozenset(
    {"feel_line", "sensation", "experience", "activation_pattern", "honest_feel"}
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(ent: MapEntry) -> Dict[str, Any]:
    return {
        "device_id": ent.device_id,
        "organ_class": ent.organ_class,
        "stub_id": ent.stub_id,
        "body_site": ent.body_site,
        "approved_by": ent.approved_by,
        "approved_at": ent.approved_at,
        "notes": ent.notes,
    }


def save_organ_map(path: Path, entries: List[MapEntry]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "entries": [_row(e) for e in entries]}
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


class WorkshopPen:
    """Fixture naming room. Three verbs. Never a Sensation."""

    def __init__(
        self,
        map_path: Path,
        present: Optional[List[str]] = None,
    ) -> None:
        self.map_path = Path(map_path)
        self.present = [str(x) for x in (present or []) if str(x).strip()]
        if not self.map_path.is_file():
            save_organ_map(self.map_path, [])
        self.entries = load_organ_map(self.map_path, fail_open=False)

    def _save(self) -> None:
        save_organ_map(self.map_path, self.entries)

    def _entry(self, device_id: str) -> Optional[MapEntry]:
        for e in self.entries:
            if e.device_id == device_id:
                return e
        return None

    def _holder(self, body_site: str, *, except_id: str = "") -> Optional[str]:
        site = str(body_site or "").strip()
        if not site:
            return None
        for e in self.entries:
            if e.device_id == except_id:
                continue
            if e.body_site == site and (e.approved_by or "") in ("human", "hi"):
                return e.device_id
        return None

    def _tick_reject(self, organ: Optional[str], stub: Optional[str]) -> Optional[str]:
        if (stub or "") == TICK_STUB and (organ or "") in REJECT_ON_TICK:
            return "sight and hearing do not sit on the tick seat"
        return None

    def _verbs(self, device_id: str) -> Dict[str, Dict[str, Any]]:
        ent = self._entry(device_id)
        held = None
        if ent and ent.body_site:
            held = self._holder(ent.body_site, except_id=device_id)
        confirm_why = "free to name"
        confirm_ok = ent is None
        if ent is not None:
            confirm_ok = False
            confirm_why = "already named; use override or park"
        override_ok = ent is not None
        override_why = "row can change" if ent else "no row to override"
        park_ok = ent is not None
        park_why = "bind can be cleared" if ent else "nothing seated to park"
        if held:
            confirm_why = f"site held by {held}"
        return {
            "confirm": {"allowed": confirm_ok, "why": confirm_why},
            "override": {"allowed": override_ok, "why": override_why},
            "park": {"allowed": park_ok, "why": park_why},
        }

    def view(self) -> Dict[str, Any]:
        ids = []
        for did in list(self.present) + [e.device_id for e in self.entries]:
            if did not in ids:
                ids.append(did)
        board = []
        for did in ids:
            ent = self._entry(did)
            holder = self._holder(ent.body_site, except_id=did) if ent and ent.body_site else None
            if ent is None:
                occupancy = "unnamed"
            elif holder:
                occupancy = f"site held by {holder}"
            elif ent.body_site:
                occupancy = "seated"
            else:
                occupancy = "row without a site"
            feeds = bool(
                ent
                and (ent.stub_id or "") == TICK_STUB
                and (ent.organ_class or "") in TICK_ORGANS
                and ent.body_site
                and (ent.approved_by or "") in ("human", "hi")
            )
            board.append(
                {
                    "device_id": did,
                    "present": did in self.present,
                    "talk": "fixture address, not an ACK",
                    "occupancy": occupancy,
                    "feeds_tick_seat": feeds,
                    "row": _row(ent) if ent else None,
                    "verbs": self._verbs(did),
                }
            )
        out = {
            "ok": True,
            "workshop": "naming-room",
            "note": "Diagnostics only. Confirm, override, park. Not a live chip.",
            "rows": [_row(e) for e in self.entries],
            "present": list(self.present),
            "board": board,
        }
        leaked = _FEEL_KEYS.intersection(out.keys())
        if leaked:
            raise RuntimeError(f"naming room leaked {sorted(leaked)}")
        return out

    def confirm(
        self,
        device_id: str,
        organ_class: str,
        stub_id: str,
        body_site: str,
        notes: str = "",
        approved_by: str = "hi",
    ) -> Dict[str, Any]:
        did = str(device_id or "").strip()
        if not did:
            return {"ok": False, "error": "device_id required", "board": self.view()["board"]}
        if self._entry(did) is not None:
            return {
                "ok": False,
                "error": "already named; use override or park",
                "board": self.view()["board"],
            }
        organ = str(organ_class or "").strip()
        stub = str(stub_id or "").strip()
        site = str(body_site or "").strip()
        reject = self._tick_reject(organ, stub)
        if reject:
            return {"ok": False, "error": reject, "board": self.view()["board"]}
        holder = self._holder(site)
        if holder:
            return {
                "ok": False,
                "error": f"site held by {holder}",
                "disposition": "parked_site_occupied",
                "board": self.view()["board"],
            }
        who = approved_by if approved_by in ("hi", "human") else "hi"
        self.entries.append(
            MapEntry(
                device_id=did,
                organ_class=organ or None,
                stub_id=stub or None,
                body_site=site or None,
                approved_by=who,
                approved_at=_now(),
                notes=str(notes or ""),
            )
        )
        self._save()
        return {"ok": True, "verb": "confirm", "board": self.view()["board"]}

    def override(
        self,
        device_id: str,
        organ_class: Optional[str] = None,
        stub_id: Optional[str] = None,
        body_site: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        did = str(device_id or "").strip()
        ent = self._entry(did)
        if ent is None:
            return {"ok": False, "error": "no row to override", "board": self.view()["board"]}
        organ = ent.organ_class if organ_class is None else str(organ_class).strip()
        stub = ent.stub_id if stub_id is None else str(stub_id).strip()
        site = ent.body_site if body_site is None else str(body_site).strip()
        reject = self._tick_reject(organ, stub)
        if reject:
            return {"ok": False, "error": reject, "board": self.view()["board"]}
        holder = self._holder(site or "", except_id=did)
        if holder:
            return {
                "ok": False,
                "error": f"site held by {holder}",
                "disposition": "parked_site_occupied",
                "board": self.view()["board"],
            }
        ent.organ_class = organ or None
        ent.stub_id = stub or None
        ent.body_site = site or None
        if notes is not None:
            ent.notes = str(notes)
        ent.approved_by = ent.approved_by or "hi"
        ent.approved_at = _now()
        self._save()
        return {"ok": True, "verb": "override", "board": self.view()["board"]}

    def park(self, device_id: str) -> Dict[str, Any]:
        did = str(device_id or "").strip()
        ent = self._entry(did)
        if ent is None:
            return {"ok": False, "error": "nothing seated to park", "board": self.view()["board"]}
        self.entries = [e for e in self.entries if e.device_id != did]
        self._save()
        return {"ok": True, "verb": "park", "board": self.view()["board"]}
