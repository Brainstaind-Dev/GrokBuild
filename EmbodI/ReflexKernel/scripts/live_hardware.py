"""Bind the live ADS1115 4-channel front FSR pads into a standalone Saddle kernel.

Reuses the exact proven live wiring from HIAgent/scripts/live_fsr4_touch_to_mind.py
(live branch of its kernel builder): HardwareSensorReader connected to the live chip,
ADS1115ChannelEnumerator on the configured i2c bus/address, the reader bound as
the AfferentBus live pad reader, and the witnessed rest/ceiling sittings seeded.

Unlike the kernel's own fail-open boot, a live hardware config requested here
fails loudly when smbus2 or the ADS1115 is missing. No fake zeros.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, List

_RK_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _RK_ROOT.parents[1]
_PROVEN_LIVE_SCRIPT = _REPO_ROOT / "HIAgent" / "scripts" / "live_fsr4_touch_to_mind.py"


class LiveHardwareError(RuntimeError):
    """A live ADS1115 hardware config was requested but the hardware is not usable."""


def is_live_hardware_config(cfg: Any) -> bool:
    """True when the config asks for the live multi-channel ADS1115 through AfferentBus.

    Requires hardware enabled, fsr_channels > 1, afferent enabled, and no force_fsr
    bench hold. Simulation, single-channel and fixture (pr1) configs return False.
    """
    perception = getattr(cfg, "perception", None)
    hw = getattr(perception, "hardware", None)
    aff = getattr(perception, "afferent", None)
    if hw is None or aff is None:
        return False
    enabled_sensors = list(getattr(perception, "enabled_sensors", []) or [])
    hw_on = bool(getattr(hw, "enabled", False)) or "hardware" in enabled_sensors
    return (
        hw_on
        and int(getattr(hw, "fsr_channels", 1) or 1) > 1
        and bool(getattr(aff, "enabled", False))
        and getattr(hw, "force_fsr", None) is None
    )


def _proven_live_module() -> Any:
    """Load the proven live script by path (read-only reuse; the file is not modified)."""
    if not _PROVEN_LIVE_SCRIPT.is_file():
        raise LiveHardwareError(
            "proven live wiring not found at " + str(_PROVEN_LIVE_SCRIPT) + "; cannot bind live ADS1115"
        )
    spec = importlib.util.spec_from_file_location("_embodi_proven_live_fsr4", _PROVEN_LIVE_SCRIPT)
    if spec is None or spec.loader is None:
        raise LiveHardwareError("cannot load " + str(_PROVEN_LIVE_SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bind_live_hardware(kernel: Any, cfg: Any) -> List[str]:
    """Bind live ADS1115 (AIN0..AIN3) into kernel. Returns the present device ids.

    Raises LiveHardwareError with an actionable message if smbus2 is missing or the
    chip does not ACK. Never falls back to a fake bus.
    """
    hw = cfg.perception.hardware
    bus_id = int(getattr(hw, "i2c_bus", 1))
    address = int(getattr(hw, "i2c_address", 0x48))
    channels = tuple(range(int(getattr(hw, "fsr_channels", 4) or 4)))
    where = "ADS1115 on i2c%d:0x%02x" % (bus_id, address)

    try:
        import smbus2  # type: ignore  # noqa: F401

        have_smbus2 = True
    except Exception:
        have_smbus2 = False
    if not have_smbus2:
        raise LiveHardwareError(
            "live hardware config needs smbus2 to reach the " + where + ", but smbus2 is not "
            "installed. On the Pi install it with: pip install 'reflexkernel[pi]' "
            "(or pip install smbus2). Refusing to serve fake readings."
        )

    from reflexkernel.abstraction.hardware import HardwareSensorReader
    from reflexkernel.perception.afferent_bus import ADS1115ChannelEnumerator
    from reflexkernel.perception.hardware_sensor import HardwareSensor

    hs = kernel.perception.get("hardware") if kernel.perception is not None else None
    if not isinstance(hs, HardwareSensor) or kernel.afferent is None:
        raise LiveHardwareError(
            "live hardware config did not create a HardwareSensor + AfferentBus; check the config"
        )

    enumerator = ADS1115ChannelEnumerator(bus_id=bus_id, address=address, channels=channels)
    present = list(enumerator.enumerate() or [])
    if not present:
        raise LiveHardwareError(
            where + " did not ACK (chip absent, I2C disabled, or no permission on /dev/i2c-"
            + str(bus_id) + "; check i2cdetect and i2c group membership). Refusing to serve fake readings."
        )

    reader = HardwareSensorReader(hw.model_dump())
    if not reader.connect():
        raise LiveHardwareError(
            where + " ACKed enumeration but the reader could not connect. Refusing to serve fake readings."
        )

    # The organ map path in the config is relative to EmbodI/ReflexKernel. If Saddle was
    # started from another cwd the bus loaded no entries; load the map from the RK root.
    if not getattr(kernel.afferent, "entries", None):
        from reflexkernel.perception.afferent_bus import load_organ_map

        raw = getattr(cfg.perception.afferent, "map_path", None)
        candidates = []
        if raw:
            candidates = [Path(raw)] if Path(raw).is_absolute() else [Path.cwd() / raw, _RK_ROOT / raw]
        for cand in candidates:
            if cand.is_file():
                kernel.afferent.map_path = cand
                kernel.afferent.entries = load_organ_map(cand, fail_open=True)
                break
        if not getattr(kernel.afferent, "entries", None):
            raise LiveHardwareError(
                "organ map " + repr(raw) + " could not be loaded (looked in cwd and "
                + str(_RK_ROOT) + "). Start Saddle from EmbodI/ReflexKernel."
            )

    kernel.afferent.enumerator = enumerator
    kernel.afferent.bind_live_reader("hardware_pad", reader)

    proven = _proven_live_module()
    proven._seed_witnessed_sittings(hs)

    # Apply the wrap now so the seat backend is the live reader before the first tick.
    kernel.afferent.poll(force=True)
    kernel._apply_afferent_wrap()
    if getattr(hs, "_backend", None) is not reader:
        raise LiveHardwareError(
            "live reader was not seated through AfferentBus; present=" + repr(present)
            + ". Check the organ map approvals."
        )
    return present
