"""
Perception package.

Public surface:
    from reflexkernel.perception import SimulationSensor, SensorRegistry
"""

from .base import Sensor, SensorRegistry
from .extract_tier1 import extract_tier1
from .hardware_sensor import HardwareSensor
from .simulation import SimulationSensor

__all__ = ["Sensor", "SensorRegistry", "SimulationSensor", "HardwareSensor", "extract_tier1"]

# Optional re-exports (will succeed only when deps present)
try:
    from .vision import VisionSensor  # noqa: F401
    __all__.append("VisionSensor")
except Exception:
    pass

# Legacy AudioSensor stays importable as reflexkernel.perception.AudioSensor,
# but it is loaded only when that name is requested. Importing this package
# (or a submodule such as ics43434_adapter) must not import audio.py, which
# imports sounddevice when that library is installed.
def __getattr__(name: str):
    if name == "AudioSensor":
        from .audio import AudioSensor

        return AudioSensor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
