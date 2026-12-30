"""H-an (a): ears section in the bench digest, and the --ears launch option."""
from __future__ import annotations

import json
from pathlib import Path

from HIAgent.bench import live_launch as LL
from HIAgent.bench import summarize as S


def _line(i, ok=True, reason=None, hold=None, env=None, **extra):
    d = {
        "t": "ear_hop" if ok else "ear_gap",
        "ts": "2026-12-29T00:00:00.000Z",
        "run_id": "20261229T000000Z",
        "header": {"provenance": "hardware", "source_path": "hw:ics43434_stereo",
                   "session_id": "s", "hop_index": i, "t_read": float(i)},
        "ok": ok, "reason": reason, "hold": hold, "envelope": env,
    }
    d.update(extra)
    return d


def _bench(tmp_path: Path) -> Path:
    p = tmp_path / "bench_20261229T000000Z.jsonl"
    p.write_text(json.dumps({"t": "session_start", "ts": "2026-12-29T00:00:00Z", "backend": "saddle"}) + "\n")
    return p


def test_ears_off_digest_is_unchanged(tmp_path):
    p = _bench(tmp_path)
    assert S.render_ears_section(p) == []
    assert S.ears_path_for(p).name == "ears_20261229T000000Z.jsonl"
    assert not list(tmp_path.glob("ears_*"))


def test_ears_section_counts(tmp_path):
    p = _bench(tmp_path)
    recs = [
        _line(0, ok=False, reason="EAR_OPENED"),
        _line(1, hold="present", env=0.2),
        _line(2, hold="present", env=0.5),
        _line(3, hold="empty", env=0.1),
        _line(4, ok=False, reason="READ_ERROR"),
        _line(5, ok=False, reason="TEE_OVERRUN", gap_hop_start=5, gap_hop_end=7),
    ]
    S.ears_path_for(p).write_text("".join(json.dumps(r) + "\n" for r in recs))
    s = S.ears_summary(recs)
    assert s == {
        "hops": 3,
        "holds": {"present": 2, "empty": 1},
        "gaps": {"EAR_OPENED": 1, "READ_ERROR": 1, "TEE_OVERRUN": 3},
        "envelope_max": {"hw:ics43434_stereo": 0.5},
    }
    text = "\n".join(S.render_ears_section(p))
    assert "## Ears witness" in text
    assert "Hops heard: 3" in text
    assert "TEE_OVERRUN 3" in text
    out = tmp_path / "d.md"
    assert S.main([str(p), "--out", str(out)]) == 0
    assert "## Ears witness" in out.read_text()
    digest = LL.write_digest(p)
    assert digest is not None and "## Ears witness" in digest.read_text()


def test_ears_flag_is_opt_in():
    from HIAgent.cli import _build_parser

    p = _build_parser()

    LL.add_live_arguments(p)
    a = p.parse_args(["bench", "--live"])
    assert a.ears is False
    assert Path(a.saddle_config) == LL.DEFAULT_SADDLE_CONFIG
    b = p.parse_args(["bench", "--live", "--ears"])
    assert b.ears is True
    assert LL.LIVE_EARS_SADDLE_CONFIG.name == "front_fsr_4ch_live_ears.yaml"
    assert LL.LIVE_EARS_SADDLE_CONFIG.is_file()


def test_recorder_accepts_shared_stamp(tmp_path):
    from HIAgent.bench.recorder import BenchSessionRecorder

    r = BenchSessionRecorder(tmp_path, stamp="20261229T000000Z")
    r.close()
    assert r.path.name == "bench_20261229T000000Z.jsonl"
