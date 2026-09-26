"""Lightweight naming-room page and JSON door.

Run from EmbodI/ReflexKernel:

    python -m reflexkernel.perception.workshop_http

127.0.0.1 only. Fixture map. Not the live saddle.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlparse

from reflexkernel.perception.workshop_pen import WorkshopPen

FIXTURE_ID = "i2c1:0x48:ain0"
DEFAULT_MAP = (
    Path(__file__).resolve().parents[3] / "configs" / "workshop_naming_room.yaml"
)
HOST = "127.0.0.1"
PORT = 8766

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Naming room</title>
<style>
  body { font: 15px/1.45 Georgia, serif; margin: 2rem auto; max-width: 40rem;
         color: #1c1915; background: #f4f0e8; }
  h1 { font-weight: normal; font-size: 1.4rem; }
  p.note { color: #5c564c; }
  article { border-top: 1px solid #d9d1c3; padding: 1rem 0; }
  .id { font-family: ui-monospace, monospace; font-size: 0.92rem; }
  label { display: block; margin: 0.35rem 0; }
  input { font: inherit; width: 18rem; }
  button { font: inherit; margin-right: 0.4rem; }
  .why { color: #5c564c; font-size: 0.92rem; }
  .err { color: #8a2a2a; }
</style>
</head>
<body>
<h1>Naming room</h1>
<p class="note">Diagnostics only. Confirm, override, or park a fixture address.
This is not a feeling, and it is not a live chip.</p>
<div id="board"></div>
<script>
async function load() {
  const res = await fetch('/api/naming-room');
  const data = await res.json();
  const root = document.getElementById('board');
  root.innerHTML = '';
  for (const item of data.board) {
    const el = document.createElement('article');
    const row = item.row || {};
    el.innerHTML = `
      <div class="id">${item.device_id}</div>
      <div class="why">${item.talk} · ${item.occupancy}${item.present ? ' · present on the fixture bus' : ''}</div>
      <label>organ <input name="organ_class" value="${row.organ_class || 'touch'}"></label>
      <label>stub <input name="stub_id" value="${row.stub_id || 'hardware_pad'}"></label>
      <label>site <input name="body_site" value="${row.body_site || 'torso_front'}"></label>
      <label>notes <input name="notes" value="${row.notes || ''}"></label>
      <p class="err"></p>`;
    const err = el.querySelector('.err');
    function fields() {
      const q = (n) => el.querySelector(`[name="${n}"]`).value;
      return {
        device_id: item.device_id,
        organ_class: q('organ_class'),
        stub_id: q('stub_id'),
        body_site: q('body_site'),
        notes: q('notes'),
      };
    }
    for (const verb of ['confirm', 'override', 'park']) {
      const spec = item.verbs[verb];
      const b = document.createElement('button');
      b.textContent = verb;
      b.disabled = !spec.allowed;
      b.title = spec.why;
      b.onclick = async () => {
        const res = await fetch('/api/naming-room/' + verb, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(fields()),
        });
        const body = await res.json();
        if (!body.ok) { err.textContent = body.error || 'refused'; return; }
        load();
      };
      el.appendChild(b);
      if (!spec.allowed) {
        const w = document.createElement('span');
        w.className = 'why';
        w.textContent = spec.why;
        el.appendChild(w);
      }
    }
    root.appendChild(el);
  }
}
load();
</script>
</body>
</html>
"""


def make_pen(map_path: Path | None = None) -> WorkshopPen:
    path = Path(map_path) if map_path else DEFAULT_MAP
    return WorkshopPen(path, present=[FIXTURE_ID])


def build_handler(pen: WorkshopPen):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: Dict[str, Any]) -> None:
            self._send(code, json.dumps(payload).encode("utf-8"), "application/json")

        def _read(self) -> Dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(n)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/api/naming-room":
                self._json(200, pen.view())
                return
            self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read()
            did = str(body.get("device_id") or "")
            if path == "/api/naming-room/confirm":
                out = pen.confirm(
                    did,
                    str(body.get("organ_class") or ""),
                    str(body.get("stub_id") or ""),
                    str(body.get("body_site") or ""),
                    notes=str(body.get("notes") or ""),
                )
            elif path == "/api/naming-room/override":
                out = pen.override(
                    did,
                    organ_class=body.get("organ_class"),
                    stub_id=body.get("stub_id"),
                    body_site=body.get("body_site"),
                    notes=body.get("notes"),
                )
            elif path == "/api/naming-room/park":
                out = pen.park(did)
            else:
                self._json(404, {"ok": False, "error": "not found"})
                return
            self._json(200 if out.get("ok") else 409, out)

    return Handler


def serve(host: str = HOST, port: int = PORT, map_path: Path | None = None) -> None:
    pen = make_pen(map_path)
    httpd = ThreadingHTTPServer((host, port), build_handler(pen))
    print(f"naming room at http://{host}:{port}/", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    serve()
