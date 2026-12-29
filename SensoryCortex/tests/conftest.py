"""SensoryCortex tests: block real I2C (Bob's standing rule: no I2C probes without authorization)."""
import sys
import types

import pytest

REAL_I2C_ATTEMPTS: list = []


class RealI2CBlocked(BaseException):
    """Raised when a test reaches a real I2C bus constructor without injecting a fake."""


class _BlockedSMBus:
    _guard_stub = True

    def __init__(self, *args, **kwargs):
        REAL_I2C_ATTEMPTS.append((args, kwargs))
        raise RealI2CBlocked("real I2C bus open blocked in tests: inject a fake bus")


def _install() -> None:
    for name in ("smbus2", "smbus"):
        mod = sys.modules.get(name)
        if mod is None:
            try:
                mod = __import__(name)
            except Exception:
                if name == "smbus":
                    continue
                mod = types.ModuleType(name)
                sys.modules[name] = mod
        if mod is not None and not getattr(getattr(mod, "SMBus", None), "_guard_stub", False):
            mod.SMBus = _BlockedSMBus


def pytest_configure(config):
    _install()


@pytest.fixture(autouse=True)
def _no_real_i2c():
    _install()
    before = len(REAL_I2C_ATTEMPTS)
    yield
    new = REAL_I2C_ATTEMPTS[before:]
    if new:
        del REAL_I2C_ATTEMPTS[before:]
        raise RealI2CBlocked(f"test attempted to open a real I2C bus: {new!r}")
