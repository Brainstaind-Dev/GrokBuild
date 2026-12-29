"""Real-I2C guard for processes spawned by HIAgent tests (e.g. `HIAgent bench --live`).

Loaded at interpreter startup because HIAgent/tests/conftest.py puts this directory
on PYTHONPATH. Replaces smbus2.SMBus with a stub that raises, unless the test put its
own fake smbus2 earlier on sys.path (the fakechip fixture does that).
"""
import sys
import types


class RealI2CBlocked(BaseException):
    """A test subprocess tried to open a real I2C bus without injecting a fake."""


class _BlockedSMBus:
    _guard_stub = True

    def __init__(self, *args, **kwargs):
        raise RealI2CBlocked(
            "real I2C bus open blocked in test subprocess: put a fake smbus2 on PYTHONPATH"
        )


def _guard(name):
    mod = sys.modules.get(name)
    if mod is None:
        try:
            mod = __import__(name)
        except BaseException:
            return
    if mod is None or getattr(getattr(mod, "SMBus", None), "_guard_stub", False):
        return
    # A test-provided fake smbus2 (fakechip fixture) lives outside site-packages: leave it.
    where = str(getattr(mod, "__file__", "") or "")
    if "site-packages" not in where and "dist-packages" not in where:
        return
    mod.SMBus = _BlockedSMBus


for _n in ("smbus2", "smbus"):
    _guard(_n)
