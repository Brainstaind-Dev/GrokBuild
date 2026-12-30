"""Auditory items reach the mind's experience beside touch, labeled auditory."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception.live_auditory_path import (
    LiveAuditoryPath,
    active_live_auditory_path,
)
from SensoryCortex.integration import (
    auditory_recall,
    experience_to_dict,
    reset_auditory_recall,
    try_create_cortex,
)
from SensoryCortex.auditory_mind_policy import (
    AuditoryDecision,
    register_auditory_mind_policy,
)

SR = 48000
HOP48 = 2400


def tone_frames(hops: int, amp: float = 0.4) -> np.ndarray:
    t = np.arange(hops * HOP48) / SR
    left = amp * np.sin(2 * np.pi * 440 * t + 0.2)
    right = (amp * 0.5) * np.sin(2 * np.pi * 660 * t + 0.4)
    l = ics.pack_s32_24in32(left) | (1 << 8)
    r = ics.pack_s32_24in32(right) | (1 << 8)
    return np.stack([l, r], axis=1)


def wait_until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def experience():
    cortex = try_create_cortex(mode="embedded")
    update = cortex.process_coherent_input(
        {
            "sensations": [],
            "body_state": {},
            "affective": {"valence": 0.0, "arousal": 0.1},
        },
        force=True,
    )
    return experience_to_dict(update)


def test_ears_off_experience_has_no_auditory_key():
    assert active_live_auditory_path() is None
    exp = experience()
    assert "auditory" not in exp
    before = json.dumps(exp, sort_keys=True, default=str)
    again = experience()
    assert "auditory" not in again
    assert json.dumps({k: again[k] for k in again if k != "timestamp"}, sort_keys=True, default=str)
    assert "auditory" not in json.loads(before)


def test_auditory_hops_and_ear_opened_reach_experience_labeled():
    reset_auditory_recall()
    bus = ics.FakeI2SPCMBus(tone_frames(16, amp=0.5))
    path = LiveAuditoryPath(bus=bus)
    try:
        st = path.start()
        assert st.state == "listening"
        assert wait_until(lambda: path.steps >= 8)
        exp = experience()
        aud = exp["auditory"]
        assert aud["modality"] == "auditory"
        assert aud["policy"] == "pass_through"
        held = aud["held"]
        assert held
        assert all(item["modality"] == "auditory" for item in held)
        assert all(item["source_path"] == "hw:ics43434_stereo" for item in held)
        assert all(item["provenance"] == "hardware" for item in held)
        gaps = [i for i in held if i["kind"] == "gap"]
        hops = [i for i in held if i["kind"] == "hop"]
        assert any(g["reason"] == "EAR_OPENED" for g in gaps)
        assert hops
        hop = hops[0]
        assert hop["hold"] is not None
        assert hop["envelope"] is not None
        assert "left_envelope" not in hop
        assert "right_envelope" not in hop
        assert "salient_sensations" in exp
        for s in exp["salient_sensations"]:
            assert s.get("modality") != "auditory"
        kept = auditory_recall()
        assert [k["hop_index"] for k in kept] == [h["hop_index"] for h in held]
    finally:
        path.stop()
    assert active_live_auditory_path() is None


def test_absent_ears_arrive_as_ears_absent_gap():
    reset_auditory_recall()
    busy = ics.FakeI2SPCMBus(tone_frames(4), fail_open=True)
    path = LiveAuditoryPath(bus=busy)
    st = path.start()
    assert st.state == "absent"
    try:
        exp = experience()
        held = exp["auditory"]["held"]
        assert len(held) == 1
        assert held[0]["kind"] == "gap"
        assert held[0]["reason"] == "EARS_ABSENT"
        assert held[0]["modality"] == "auditory"
    finally:
        path.stop()


def test_policy_seam_swaps_held_and_kept(tmp_path):
    reset_auditory_recall()

    class HoldOnly:
        name = "hold_only_test"

        def decide(self, items):
            return AuditoryDecision(held=[dict(i) for i in items], kept=[])

    register_auditory_mind_policy(HoldOnly())
    bus = ics.FakeI2SPCMBus(tone_frames(12, amp=0.5))
    path = LiveAuditoryPath(bus=bus)
    cfg = tmp_path / "auditory_mind_policy_test.yaml"
    cfg.write_text(
        "perception:\n  live_auditory:\n    enabled: true\n    mind_policy: hold_only_test\n",
        encoding="utf-8",
    )
    from reflexkernel.config import load_config
    load_config(cfg)
    try:
        path.start()
        assert wait_until(lambda: path.steps >= 6)
        exp = experience()
        assert exp["auditory"]["policy"] == "hold_only_test"
        assert exp["auditory"]["held"]
        assert auditory_recall() == []
    finally:
        load_config()
        path.stop()


def test_virtual_provenance_does_not_enter_mind_items():
    bus = ics.FakeI2SPCMBus(tone_frames(8))
    path = LiveAuditoryPath(bus=bus)
    try:
        path.start()
        assert wait_until(lambda: path.steps >= 2)
        tee = path.hop_tee
        assert tee.provenance == "hardware"
        items = path.drain_mind_items()
        assert all(i["provenance"] == "hardware" for i in items)
    finally:
        path.stop()


def test_virtual_auditory_bank_stays_off_afferent_bus():
    import ast
    from reflexkernel.perception import auditory_bank_core as core
    here = Path(core.__file__).parent
    for name in ("auditory_bank_core.py", "virtual_auditory_bank.py", "live_auditory_path.py"):
        tree = ast.parse((here / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all("afferent" not in a.name.lower() for a in node.names), name
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").lower()
                assert "afferent" not in mod, name
            elif isinstance(node, ast.Name):
                assert "afferent" not in node.id.lower(), name
            elif isinstance(node, ast.Attribute):
                assert "afferent" not in node.attr.lower(), name


def test_no_synthetic_sound_reaches_the_mind():
    """Live mind items are hardware only. A virtual tee record is dropped."""
    from reflexkernel.perception.auditory_hop_tee import HopTee

    reset_auditory_recall()
    path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(tone_frames(2), fail_open=True))
    path.start()
    try:
        virtual = HopTee(provenance="virtual", source_path="virtual")
        path.absent_tee = virtual
        path._mind_sub = virtual.subscribe("mind")
        virtual.publish_gap("EAR_OPENED", "synthetic")
        items = path.drain_mind_items()
        assert items == []
        exp = experience()
        held = exp["auditory"]["held"]
        assert all(i["provenance"] == "hardware" for i in held)
        assert all(i.get("error") != "synthetic" for i in held)
    finally:
        path.stop()


def test_reconnect_gap_reaches_experience_as_read_error_then_ear_opened():
    reset_auditory_recall()
    bus = ics.FakeI2SPCMBus(tone_frames(40, amp=0.5))
    path = LiveAuditoryPath(bus=bus)
    try:
        path.start()
        assert wait_until(lambda: path.steps >= 8)
        bus.push_script(OSError("break"))
        assert wait_until(lambda: path.adapter is not None and path.adapter.reconnect_attempts >= 1)
        assert wait_until(lambda: path.steps >= 16)
        exp = experience()
        reasons = [i["reason"] for i in exp["auditory"]["held"] if i["kind"] == "gap"]
        assert "READ_ERROR" in reasons
        assert reasons.count("EAR_OPENED") >= 2
        assert reasons.index("READ_ERROR") < len(reasons) - 1
    finally:
        path.stop()


def test_auditory_recall_keeps_only_newest_items_in_order():
    from reflexkernel.perception.auditory_hop_tee import DEFAULT_QUEUE_HOPS, HOP, STREAM_A_LOG_HOPS
    from SensoryCortex.integration import AUDITORY_RECALL_MAX_ITEMS

    assert AUDITORY_RECALL_MAX_ITEMS == STREAM_A_LOG_HOPS
    cap = AUDITORY_RECALL_MAX_ITEMS

    reset_auditory_recall()
    path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(tone_frames(2), fail_open=True))
    cortex = try_create_cortex(mode="embedded")
    update = cortex.process_coherent_input(
        {
            "sensations": [],
            "body_state": {},
            "affective": {"valence": 0.0, "arousal": 0.1},
        },
        force=True,
    )

    published = []

    def record():
        exp = experience_to_dict(update)
        published.extend(exp["auditory"]["held"])

    try:
        path.start()
        record()  # initial EARS_ABSENT gap
        tee = path.hop_tee
        total = cap + DEFAULT_QUEUE_HOPS // 2
        hop = np.zeros(HOP, dtype=np.float64)
        while len(published) < total:
            count = min(DEFAULT_QUEUE_HOPS, total - len(published))
            for _ in range(count):
                idx = tee.next_hop_index
                if idx % 10 == 0:
                    tee.publish_gap("READ_ERROR", "test gap")
                else:
                    tee.publish_hop(hop, {"hold": "empty", "envelope": 0.0})
            before = len(published)
            record()
            assert len(published) - before == count
            if len(published) < cap:
                assert auditory_recall() == published

        assert len(published) == total
        recall = auditory_recall()
        assert len(recall) == cap
        assert recall == published[-cap:]
        assert [i["hop_index"] for i in recall] == list(range(total - cap, total))
        assert any(i["kind"] == "gap" for i in recall)
        assert any(i["kind"] == "hop" for i in recall)

        # A newer gap evicts the oldest item just like a hop does.
        tee.publish_gap("READ_ERROR", "newest gap")
        record()
        recall = auditory_recall()
        assert len(recall) == cap
        assert recall == published[-cap:]
        assert recall[-1]["kind"] == "gap" and recall[-1]["error"] == "newest gap"
    finally:
        path.stop()
        reset_auditory_recall()
