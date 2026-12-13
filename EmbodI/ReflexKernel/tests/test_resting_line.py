"""
R149-R150 resting-line record slice (sim only). Crosstalk main bde56b8 (12-11): checks q7, q9 here;
q8 (felt unchanged) lives beside g1 in test_c1_record.py. R151 (how rest reaches her) is untouched.

Green says the software keeps the resting line whole. It says nothing about a real organ, ACK, or flesh.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List

import pytest

from reflexkernel.abstraction.hardware import ADS1115AIN0Bus, ADS1115_CONFIG_AIN0, FakeAIN0Bus, HardwareSensorReader
from reflexkernel.perception.hardware_sensor import HardwareSensor
from reflexkernel.perception.rest_sitting import RestTexture, describe_sitting
from reflexkernel.types import Residual, ResidualReason as R, ResidualState as S, RestStatus
from tests.g1_felt_trace import Q7_HISTOGRAM, q7_idle_reads

CFG_TRACE = 0x42A3  # the 11-15 trace's config word (not the reader's 0xC383)


def _seat_on(bus) -> HardwareSensor:
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    s = HardwareSensor({"fail_open": True})
    s.bind_backend(rd)
    s.start()
    return s


def _poll_counts(s: HardwareSensor, bus: FakeAIN0Bus, counts: List[int]) -> List[Residual]:
    out = []
    for v in counts:
        bus.ain0 = v
        s.poll()
        out.append(s.last_records[0])
    return out


# ----------------------------------------------------------------------------- R149


@pytest.mark.parametrize("count", [-32768, -3, -1, 0, 1, 2, 25780, 32767])
def test_r149_signed_count_kept_whole_with_its_config_word(count):
    bus = FakeAIN0Bus(0, config_word=CFG_TRACE)
    s = _seat_on(bus)
    r = _poll_counts(s, bus, [count])[0]
    assert r.raw_counts == count and type(r.raw_counts) is int  # never clamped, never a float
    assert r.config_word == CFG_TRACE
    assert r.force == max(0.0, min(1.0, count / 32767.0))  # the clamped unit (felt path) is untouched


def test_r149_reader_packet_is_additive_and_legacy_fsr_unchanged():
    bus = FakeAIN0Bus(-3, config_word=CFG_TRACE)
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    p = rd.read_all()
    assert p["fsr"] == [0.0, 0.0, 0.0, 0.0]  # legacy clamp, as at base
    assert (p["raw_counts"], p["config_word"]) == (-3, CFG_TRACE)


def test_r149_live_bus_declares_the_word_it_writes():
    assert ADS1115AIN0Bus.config_word == ADS1115_CONFIG_AIN0 == 0xC383


def test_r149_undeclared_config_word_stays_none_not_invented():
    bus = FakeAIN0Bus(-2)
    r = _poll_counts(_seat_on(bus), bus, [-2])[0]
    assert r.raw_counts == -2 and r.config_word is None


class _Raises:
    def read_ain0(self):
        raise IOError("nack")


def test_r149_failure_records_carry_no_counts_or_word():
    # FAULT (read raises, reconnect fails), then NOT_REACHED, plus NOT_THERE (no backend) and channels 1-3
    bus = FakeAIN0Bus(-1, config_word=CFG_TRACE)
    rd = HardwareSensorReader({})
    assert rd.connect(bus)
    s = HardwareSensor({"fail_open": True})
    s.bind_backend(rd)
    s.start()
    s.poll()
    assert s.last_records[0].raw_counts == -1
    rd._bus = _Raises()
    seen = []
    for _ in range(2):
        s.poll()
        seen.append(s.last_records[0])
    assert [(r.state, r.reason) for r in seen] == [(S.FAULT, R.READ_ERROR), (S.NOT_REACHED, R.NOT_CONNECTED)]
    nt = HardwareSensor({"fail_open": True})
    nt.start()
    nt.poll()
    for r in seen + [nt.last_records[0]] + list(s.last_records[1:]):
        assert r.raw_counts is None and r.config_word is None and r.rest_departure is None


def test_r149_garbage_count_is_fault_without_counts():
    class Junk:
        config_word = CFG_TRACE

        def read_ain0(self):
            return "junk"

    rd = HardwareSensorReader({})
    assert rd.connect(Junk())
    s = HardwareSensor({"fail_open": True})
    s.bind_backend(rd)
    s.start()
    s.poll()
    r = s.last_records[0]
    assert (r.state, r.reason, r.raw_counts, r.config_word) == (S.FAULT, R.INVALID_READING, None, None)


def test_r149_counts_in_an_invalid_packet_never_reach_the_record():
    class Mixed:
        connected = True

        def read_all(self):
            return {"fsr": [float("nan"), 0, 0, 0], "raw_counts": 5, "config_word": CFG_TRACE}

    s = HardwareSensor({"fail_open": True})
    s.bind_backend(Mixed())
    s.start()
    s.poll()
    r = s.last_records[0]
    assert (r.state, r.reason, r.raw_counts, r.config_word) == (S.FAULT, R.INVALID_READING, None, None)


def test_residual_refuses_counts_on_a_non_answer():
    kw = dict(stage_id="hardware", channel=0, site="torso_front", force=None, afterglow=None,
              afterglow_basis=None, t_read=0.0)
    with pytest.raises(ValueError):
        Residual(state=S.FAULT, reason=R.READ_ERROR, raw_counts=-1, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.NOT_THERE, reason=R.CHANNEL_ABSENT, config_word=CFG_TRACE, **kw)
    with pytest.raises(ValueError):
        Residual(state=S.QUIET, reason=None, **{**kw, "force": 0.0}, raw_counts=1.5)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- q7


def test_q7_record_keeps_every_idle_read_signed_and_histogram_matches_input():
    reads = q7_idle_reads()
    assert Counter(reads) == Counter(dict(Q7_HISTOGRAM))
    bus = FakeAIN0Bus(0, config_word=CFG_TRACE)
    recs = _poll_counts(_seat_on(bus), bus, reads)
    carried = [r.raw_counts for r in recs]
    assert carried == reads  # every read, in order, signed
    assert sum(1 for v in carried if v < 0) == sum(n for v, n in Q7_HISTOGRAM if v < 0)
    sheet = describe_sitting(carried, config_word=CFG_TRACE, witnessed_by="fixture (sim)")
    assert dict(sheet.histogram) == dict(Q7_HISTOGRAM)
    assert sheet.mean < 0 < sheet.mean_if_clamped  # the clamp flips the sign; the record does not
    assert (sheet.below_zero, sheet.at_zero, sheet.above_zero) == (450, 280, 120)
    assert (sheet.minimum, sheet.maximum) == (-3, 2) and sheet.texture is RestTexture.PRESENT
    assert sheet.reads == tuple(reads)


# ----------------------------------------------------------------------------- R150


def test_r150_unwitnessed_rest_is_none_never_zero():
    bus = FakeAIN0Bus(0, config_word=CFG_TRACE)
    s = _seat_on(bus)
    assert s.rest_sitting is None
    for r in _poll_counts(s, bus, [0, -2, 3]):
        assert r.rest_status is RestStatus.UNWITNESSED and r.rest_departure is None


def test_r150_witnessed_rest_is_the_seats_own_signed_centre_and_departures_are_signed():
    reads = q7_idle_reads()
    sheet = describe_sitting(reads, config_word=CFG_TRACE, witnessed_by="Bob (sim fixture)")
    assert sheet.mean != 0 and sheet.sd > 0
    bus = FakeAIN0Bus(0, config_word=CFG_TRACE)
    s = _seat_on(bus)
    s.set_rest_sitting(sheet)
    recs = _poll_counts(s, bus, [0, -3, 2, 25780])
    assert all(r.rest_status is RestStatus.WITNESSED for r in recs)
    assert [r.rest_departure for r in recs] == [v - sheet.mean for v in (0, -3, 2, 25780)]
    assert recs[0].rest_departure > 0  # a zero count sits ABOVE this seat's rest
    assert recs[1].state is S.QUIET  # state words are untouched: no band chosen here (Bob's pen)


def test_r150_rest_under_another_config_word_does_not_apply():
    sheet = describe_sitting(q7_idle_reads(), config_word=CFG_TRACE, witnessed_by="fixture (sim)")
    bus = FakeAIN0Bus(0, config_word=ADS1115_CONFIG_AIN0)
    s = _seat_on(bus)
    s.set_rest_sitting(sheet)
    r = _poll_counts(s, bus, [-1])[0]
    assert (r.rest_status, r.rest_departure, r.raw_counts) == (RestStatus.CONFIG_MISMATCH, None, -1)


@pytest.mark.parametrize("bad", [dict(reads=[]), dict(reads=[0, 1.5]), dict(witnessed_by=""), dict(config_word=None)])
def test_r150_a_sitting_needs_reads_a_witness_and_a_config_word(bad):
    kw: Dict[str, Any] = dict(reads=[0, -1, 1], config_word=CFG_TRACE, witnessed_by="fixture")
    kw.update(bad)
    with pytest.raises(ValueError):
        describe_sitting(kw.pop("reads"), **kw)


def test_r150_set_rest_sitting_rejects_a_bare_number():
    s = HardwareSensor({"fail_open": True})
    with pytest.raises(TypeError):
        s.set_rest_sitting(0)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- q9


@pytest.mark.parametrize("value", [0, -1, 2])
def test_q9_flat_sitting_is_carried_and_marked_texture_missing_unknown(value):
    sheet = describe_sitting([value] * 200, config_word=CFG_TRACE, witnessed_by="fixture (sim)")
    assert sheet.texture is RestTexture.MISSING_UNKNOWN and sheet.sd == 0.0
    assert sheet.reads == (value,) * 200  # carried, not dropped
    bus = FakeAIN0Bus(0, config_word=CFG_TRACE)
    s = _seat_on(bus)
    s.set_rest_sitting(sheet)
    for r in _poll_counts(s, bus, [value] * 5):
        assert r.rest_status is RestStatus.TEXTURE_MISSING_UNKNOWN  # never WITNESSED rest
        assert r.rest_departure is None and r.raw_counts == value
