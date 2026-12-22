"""scripts/server.py binds the live ADS1115 through AfferentBus for live 4-ch configs, loudly."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

RK_ROOT = Path(__file__).resolve().parents[1]
if str(RK_ROOT) not in sys.path:
    sys.path.insert(0, str(RK_ROOT))

from reflexkernel.config import load_config  # noqa: E402
from reflexkernel.kernel import ReflexKernel  # noqa: E402
from scripts import live_hardware as LH  # noqa: E402

LIVE = RK_ROOT / "configs" / "front_fsr_4ch_live.yaml"


class FakeSMBus:
    opened: list = []
    writes: list = []
    reads: list = []
    nack = False

    def __init__(self, bus_id):
        FakeSMBus.opened.append(bus_id)
        self.channel = 0

    def write_i2c_block_data(self, addr, reg, data):
        word = (data[0] << 8) | data[1]
        self.channel = ((word >> 12) & 0x7) - 4
        FakeSMBus.writes.append((addr, reg, word))

    def read_i2c_block_data(self, addr, reg, n):
        FakeSMBus.reads.append((addr, reg))
        if FakeSMBus.nack:
            raise OSError("nack")
        if reg == 0x01:
            return [0x80 | (((self.channel + 4) & 0x7) << 4), 0x83]
        v = [-8, -8, -8, -7][self.channel] & 0xFFFF
        return [(v >> 8) & 0xFF, v & 0xFF]

    def close(self):
        pass


@pytest.fixture
def fake_smbus(monkeypatch):
    FakeSMBus.opened, FakeSMBus.writes, FakeSMBus.reads, FakeSMBus.nack = [], [], [], False
    monkeypatch.setitem(sys.modules, "smbus2", types.SimpleNamespace(SMBus=FakeSMBus))
    monkeypatch.setattr("reflexkernel.abstraction.hardware.time.sleep", lambda s: None)
    return FakeSMBus


def _live_cfg():
    return load_config(LIVE)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("front_fsr_4ch_live.yaml", True),
        ("pr1_saddle_dry.yaml", False),
        ("pad_read_dry.yaml", False),
        ("sim_only.yaml", False),
        ("default.yaml", False),
        ("mcp_headless.yaml", False),
    ],
)
def test_live_config_detection(name, expected):
    assert LH.is_live_hardware_config(load_config(RK_ROOT / "configs" / name)) is expected


def test_bind_uses_exact_bus_addr_four_channels_and_seats_live_reader(fake_smbus):
    cfg = _live_cfg()
    kernel = ReflexKernel(cfg)
    try:
        present = LH.bind_live_hardware(kernel, cfg)
        assert present == ["i2c1:0x48:ain0", "i2c1:0x48:ain1", "i2c1:0x48:ain2", "i2c1:0x48:ain3"]
        assert set(fake_smbus.opened) == {1}
        assert {addr for addr, _ in fake_smbus.reads} == {0x48}
        live = kernel.afferent._live_readers.get("hardware_pad")
        assert live is not None and live.connected
        hs = kernel.perception.get("hardware")
        assert hs._backend is live
        kernel.start()
        for _ in range(3):
            kernel.step()
        recs = list(hs.last_records)
        assert [r.channel for r in recs] == [0, 1, 2, 3]
        assert [r.raw_counts for r in recs] == [-8, -8, -8, -7]
        assert {r.rest_status.value for r in recs} == {"WITNESSED"}
        words = {w for _, _, w in fake_smbus.writes}
        assert words == {0xC383, 0xD383, 0xE383, 0xF383}
    finally:
        kernel.stop()


def test_missing_smbus2_fails_loudly(monkeypatch):
    monkeypatch.setitem(sys.modules, "smbus2", None)
    cfg = _live_cfg()
    kernel = ReflexKernel(cfg)
    try:
        with pytest.raises(LH.LiveHardwareError, match="smbus2"):
            LH.bind_live_hardware(kernel, cfg)
    finally:
        kernel.stop()


def test_chip_nack_fails_loudly(fake_smbus):
    fake_smbus.nack = True
    cfg = _live_cfg()
    kernel = ReflexKernel(cfg)
    try:
        with pytest.raises(LH.LiveHardwareError, match="did not ACK"):
            LH.bind_live_hardware(kernel, cfg)
        assert "hardware_pad" not in kernel.afferent._live_readers
    finally:
        kernel.stop()


def _run_server_main(monkeypatch, config):
    import scripts.server as srv

    monkeypatch.setattr(sys, "argv", ["scripts.server", "--config", str(config), "--port", "8797"])
    called = {}
    monkeypatch.setattr(srv, "run_server", lambda **kw: called.setdefault("kernel", kw["kernel"]))
    rc = srv.main()
    kernel = called.get("kernel")
    if kernel is not None:
        viz = kernel.output.get("visualizer") if hasattr(kernel, "output") else None
        if viz is not None and getattr(viz, "_running", False):
            viz.stop()
        kernel.stop()
    return rc, kernel


def test_server_main_live_config_without_hardware_exits_2(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "smbus2", None)
    rc, kernel = _run_server_main(monkeypatch, LIVE)
    err = capsys.readouterr()
    assert rc == 2 and kernel is None
    assert "[LIVE HARDWARE ERROR]" in err.err and "smbus2" in err.err


def test_server_main_live_config_binds(monkeypatch, fake_smbus, capsys):
    rc, kernel = _run_server_main(monkeypatch, LIVE)
    out = capsys.readouterr().out
    assert rc in (None, 0) and kernel is not None
    assert "Live ADS1115 bound" in out
    assert kernel.afferent._live_readers.get("hardware_pad") is not None
    assert "reflexkernel-dev" not in out


@pytest.mark.parametrize("name", ["mcp_headless.yaml", "pr1_saddle_dry.yaml", "pad_read_dry.yaml"])
def test_server_main_non_live_configs_unchanged(monkeypatch, name, capsys):
    rc, kernel = _run_server_main(monkeypatch, RK_ROOT / "configs" / name)
    out = capsys.readouterr().out
    assert rc in (None, 0) and kernel is not None
    assert "Live ADS1115" not in out
    if kernel.afferent is not None:
        assert "hardware_pad" not in getattr(kernel.afferent, "_live_readers", {})
