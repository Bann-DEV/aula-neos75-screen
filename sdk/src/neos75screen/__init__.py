"""Host SDK for the realtime screen protocol of a patched AULA Neos75 keyboard screen."""
import os as _os

# numpy's bundled OpenBLAS spawns up to 24 worker threads on Windows (~780 MB private commit) unless capped.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    _os.environ.setdefault(_var, "1")

from .errors import (DeviceNotFound, FlashWriteWarning, ForbiddenPacket, FrameRejected, Neos75Error,
                     ProtocolError, StockFirmware, Timeout)
from .events import Event
from .protocol import (BacklightStatus, ButtonEvent, DeviceInfo, FrameDone, Hello, HwDiag,
                       KeyboardStatus, KnobEvent, PageEvent, Status, VisibilityEvent)
from .screen import FrameResult, Screen, StreamStats, Timeouts, VersionInfo
from .transport import MockTransport, ScreenInterface, Transport, enumerate_screens, open_transport

__version__ = "0.1.0"

__all__ = [
    "BacklightStatus", "ButtonEvent", "DeviceInfo", "DeviceNotFound", "Event", "FlashWriteWarning",
    "ForbiddenPacket", "FrameDone", "FrameRejected", "FrameResult", "Hello", "HwDiag", "KeyboardStatus",
    "KnobEvent", "PageEvent", "MockTransport", "Neos75Error", "ProtocolError", "Screen", "ScreenInterface",
    "Status", "StockFirmware", "StreamStats", "Timeout", "Timeouts", "Transport", "VersionInfo",
    "VisibilityEvent", "enumerate_screens", "open_transport",
]
