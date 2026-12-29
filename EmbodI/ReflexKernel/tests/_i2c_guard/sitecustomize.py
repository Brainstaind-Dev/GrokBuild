"""Real-I2C guard for processes spawned by ReflexKernel tests.

Bob's standing rule: no I2C probes without his explicit one-time authorization.
The pytest conftest guard only covers the pytest process. Some tests spawn
subprocesses, and one of them (test_c1_record / test_ha_hb_nonnumber_ceiling)
runs tests/g1_felt_trace.py against an old checkout whose kernel still connects
to the ADS1115 at boot. tests/conftest.py appends this directory to the
PYTHONPATH of every subprocess, so this module loads at interpreter startup.

smbus2.SMBus (and smbus.SMBus) become a fake that never touches /dev/i2c-*:
opening records the attempt and raises OSError, which is what the real library
raises when the bus cannot be opened. Old code that treats a missing bus as
"disconnected" behaves the same as on a host without the chip. Attempts are
appended to the file named by RK_I2C_GUARD_LOG, so the parent test can see them.

A test's own fake smbus2 that lives outside site-packages is left alone.
"""
import os
import sys

_LOG = os.environ.get("RK_I2C_GUARD_LOG", "")


class GuardedNoBusSMBus:
    _guard_stub = True

    def __init__(self, *args, **kwargs):
        if _LOG:
            try:
                with open(_LOG, "a", encoding="utf-8") as f:
                    f.write("blocked SMBus open args=%r pid=%d\n" % (args, os.getpid()))
            except Exception:
                pass
        raise OSError("real I2C bus open blocked in test subprocess (I2C guard)")

    def __getattr__(self, name):
        raise OSError("real I2C bus blocked in test subprocess (I2C guard)")


def _guard(name):
    mod = sys.modules.get(name)
    if mod is None:
        try:
            mod = __import__(name)
        except BaseException:
            return
    if mod is None or getattr(getattr(mod, "SMBus", None), "_guard_stub", False):
        return
    where = str(getattr(mod, "__file__", "") or "")
    if where and "site-packages" not in where and "dist-packages" not in where:
        return
    mod.SMBus = GuardedNoBusSMBus


for _n in ("smbus2", "smbus"):
    _guard(_n)
