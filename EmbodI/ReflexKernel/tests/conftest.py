"""Pytest configuration and shared fixtures for ReflexKernel tests."""

import pytest

from reflexkernel.config import load_config


@pytest.fixture(scope="session")
def sim_config():
    return load_config("configs/sim_only.yaml")


@pytest.fixture
def sim_only_config():
    return load_config("configs/sim_only.yaml")


# ---------------------------------------------------------------------------
# Real-I2C guard (Bob's standing rule: no I2C probes without his explicit
# one-time authorization). Every test runs with smbus2.SMBus (and smbus.SMBus)
# replaced by a stub that records the attempt and raises a BaseException, so the
# reader's `except Exception` cannot swallow it into a quiet "disconnected".
# A test that needs a bus injects one explicitly, either by handing a fake bus to
# connect(bus=...) or by putting its own fake smbus2 module in sys.modules.
# ---------------------------------------------------------------------------
import sys as _sys
import types as _types

import pytest as _pytest

REAL_I2C_ATTEMPTS: list = []


class RealI2CBlocked(BaseException):
    """Raised when a test reaches a real I2C bus constructor without injecting a fake."""


class _BlockedSMBus:
    _guard_stub = True

    def __init__(self, *args, **kwargs):
        REAL_I2C_ATTEMPTS.append((args, kwargs))
        raise RealI2CBlocked(
            "real I2C bus open blocked in tests: inject a fake bus "
            "(connect(bus=...) or a fake smbus2 module in sys.modules)"
        )


def _is_stub(obj) -> bool:
    return bool(getattr(obj, "_guard_stub", False))


def install_i2c_guard() -> None:
    """Replace the real SMBus constructors with the blocking stub (idempotent)."""
    for name in ("smbus2", "smbus"):
        mod = _sys.modules.get(name)
        if mod is None:
            try:
                mod = __import__(name)
            except Exception:
                if name == "smbus":
                    continue  # smbus is not used by the reader; only guard it if present
                mod = _types.ModuleType(name)
                _sys.modules[name] = mod
        if mod is None:
            continue
        if not _is_stub(getattr(mod, "SMBus", None)):
            mod.SMBus = _BlockedSMBus


def pytest_configure(config):
    install_i2c_guard()


@_pytest.fixture(autouse=True)
def _no_real_i2c():
    install_i2c_guard()
    before = len(REAL_I2C_ATTEMPTS)
    yield
    new = REAL_I2C_ATTEMPTS[before:]
    if new:
        del REAL_I2C_ATTEMPTS[before:]
        raise RealI2CBlocked(f"test attempted to open a real I2C bus: {new!r}")
