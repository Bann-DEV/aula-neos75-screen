"""HID transports. Every write passes the allow-list in guard.py first.

`open_transport()` uses hidapi, except on Windows when hidapi is unavailable or the device offers
dual-HID reports requiring cancellable overlapped I/O. `MockTransport` replaces the device in tests.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from types import ModuleType, TracebackType

from . import constants as c
from .errors import DeviceLost, DeviceNotFound, ForbiddenPacket
from .guard import PacketGuard
from .protocol import pad

_FEATURE_TIMEOUT_S = 2.0
_DUAL_CONTROLS = (c.RT_DUAL_START, c.RT_DUAL_COMMIT, c.RT_DUAL_ABORT)


class Transport(ABC):
    """64-byte report pipe: guarded writes, and a queue of input reports."""

    def __init__(self) -> None:
        self._guard = PacketGuard()
        self._reports: queue.Queue[bytes | None] = queue.Queue()
        self._closed = False
        self._close_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._feature_lock = threading.Lock()
        self._feature_error: OSError | None = None
        self._filter: Callable[[bytes], bool] | None = None
        self._reader: ReaderThread | None = None   # device transports: the thread that reads input reports

    @property
    def lost(self) -> OSError | None:
        """Why the handle became unusable (read failure or stalled Feature write), or None."""
        return self._feature_error or (self._reader.error if self._reader is not None else None)

    def set_report_filter(self, report_filter: Callable[[bytes], bool] | None) -> None:
        """Install a function that sees every input report first, on the receiving thread; reports for which
        it returns True are consumed and never reach `read()` (used to route unsolicited events)."""
        self._filter = report_filter

    def _deliver(self, report: bytes) -> None:
        report = pad(report[:c.REPORT_SIZE])
        if self._filter is not None and self._filter(report):
            return
        self._reports.put(report)

    def write(self, payload: bytes) -> None:
        """Pad to 64 bytes, check against the allow-list, then send. Raises ForbiddenPacket, and DeviceLost
        once the device has gone away."""
        report = pad(payload)
        with self._write_lock:
            # Control reports fence both writers. Side packets do not wait for a Feature write.
            if report[0] == c.A5 and report[1] == c.CMD_REALTIME and report[5] in _DUAL_CONTROLS:
                with self._feature_lock:
                    self._send(report, feature=False)
            else:
                self._send(report, feature=False)

    def _ready(self) -> None:
        if self._closed:
            raise OSError("HID transport closed")
        if (lost := self.lost) is not None:
            raise DeviceLost(lost)

    def _send(self, report: bytes, *, feature: bool) -> None:
        self._ready()
        if feature:
            self._guard.check_feature(report)
        else:
            self._guard.check(report)
        try:
            if feature:
                self._write_feature(report)
            else:
                self._write_report(report)
        except BaseException:
            self._guard.dual_write_failed(report)
            raise

    def supports_dual_hid(self) -> bool:
        """Whether the current OS handle can carry the 2048-byte Feature report."""
        return False

    @contextmanager
    def dual_session(self, start: bytes, features: tuple[bytes, ...], sides: tuple[bytes, ...],
                     commit: bytes, abort: bytes) -> Iterator[None]:
        """Authorize one RAM frame. The caller starts, joins both writers and commits or aborts."""
        if not self.supports_dual_hid():
            raise ForbiddenPacket("2048-byte HID Feature reports are unavailable")
        with self._write_lock, self._feature_lock:
            self._ready()
            self._guard.open_dual(start, features, sides, commit, abort)
        try:
            yield
        finally:
            with self._write_lock, self._feature_lock:
                self._guard.close_dual()

    def write_feature(self, report: bytes) -> None:
        with self._feature_lock:
            self._send(report, feature=True)

    def _write_feature(self, report: bytes) -> None:
        raise ForbiddenPacket("unsupported Feature report")

    def read(self, timeout: float) -> bytes | None:
        """Next input report (64 bytes), or None after `timeout` seconds."""
        if self._closed or self.lost is not None:
            return None
        try:
            report = self._reports.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            return None
        if report is None:
            self._wake_readers()  # pass the terminal sentinel to the next blocked reader
        return None if self._closed or self.lost is not None else report

    def read_nowait(self) -> bytes | None:
        return self.read(0)

    def _wake_readers(self) -> None:
        self._reports.put(None)

    @contextmanager
    def stream_session(self, persistent: bool = False) -> Iterator[None]:
        """Allow the BA packets of exactly one stream. B0 needs persistent=True."""
        self._guard.open_stream(persistent)
        try:
            yield
        finally:
            self._guard.close_stream()

    @abstractmethod
    def _write_report(self, report: bytes) -> None:
        """Send one checked 64-byte report."""

    def close(self) -> None:
        """Release the device after the native read and any in-flight write have returned."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._wake_readers()
            if self._reader is not None:
                self._reader.stop()
            with self._write_lock, self._feature_lock:
                self._close_device()

    def _close_device(self) -> None:
        """Release native handles, if any."""

    def __enter__(self) -> Transport:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()


class ReaderThread(threading.Thread):
    """Drains input reports into a queue so a stale report can never pass for a fresh reply."""

    def __init__(self, read_report: Callable[[int], bytes | None], deliver: Callable[[bytes], None],
                 wake_readers: Callable[[], None]) -> None:
        super().__init__(name="neos75-reader", daemon=True)
        self._read_report = read_report
        self._deliver = deliver
        self._wake_readers = wake_readers
        self._stop_event = threading.Event()
        self.error: OSError | None = None   # set when a read fails: the device is gone

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                data = self._read_report(c.READ_POLL_MS)
            except OSError as exc:
                self.error = exc
                self._wake_readers()
                return
            if data:
                self._deliver(data)

    def stop(self) -> None:
        self._stop_event.set()
        self.join()


def _hidapi() -> ModuleType | None:
    """The cython `hidapi` module, or None (not installed, or another package named `hid`)."""
    try:
        import hid
    except ImportError:
        return None
    return hid if hasattr(hid, "enumerate") and hasattr(hid, "device") else None


@dataclass(frozen=True)
class ScreenInterface:
    path: bytes | str
    serial: str | None
    usage_page: int
    usage: int
    interface_number: int | None


class HidapiTransport(Transport):
    """Transport over the `hidapi` package."""

    def __init__(self, hid: ModuleType, path: bytes | str) -> None:
        super().__init__()
        self._feature_queue: queue.SimpleQueue[tuple[bytes, Future[int]] | None] = queue.SimpleQueue()
        self._feature_thread: threading.Thread | None = None
        self._dev = hid.device()
        try:
            self._dev.open_path(os.fsencode(path))
        except OSError as exc:
            raise DeviceNotFound(f"cannot open the screen interface: {exc}") from exc
        self._reader = ReaderThread(self._read_raw, self._deliver, self._wake_readers)
        self._reader.start()

    @staticmethod
    def find_path(hid: ModuleType) -> bytes:
        return os.fsencode(_select_screen(_enumerate_screens(hid)).path)

    def _read_raw(self, timeout_ms: int) -> bytes | None:
        return bytes(self._dev.read(c.REPORT_SIZE, timeout_ms)) or None

    def _write_report(self, report: bytes) -> None:
        packet = bytes([c.REPORT_ID]) + report
        written = self._dev.write(packet)
        if written != len(packet):
            raise OSError(f"HID short/failed write: {written}/{len(packet)}")

    def supports_dual_hid(self) -> bool:
        if sys.platform != "darwin":
            return False
        # The wide descriptor has no numbered reports. Verify the entire collection
        # so a stale descriptor or an unrelated 2048-byte feature cannot qualify.
        expected = bytes.fromhex("06 60 ff 09 61 a1 01 09 62 15 00 26 ff 00 95 40 75 08 81 02 09 03 "
                                 "75 08 91 02 09 04 96 00 08 b1 02 c0")
        with self._feature_lock:
            try:
                self._ready()
                return (callable(getattr(self._dev, "send_feature_report", None))
                        and bytes(self._dev.get_report_descriptor()) == expected)
            except Exception:
                return False

    def _feature_loop(self) -> None:
        # hidapi has no cancellation API for a synchronous IOHIDDeviceSetReport.
        # The worker keeps the device alive until a timed-out native call returns.
        while (item := self._feature_queue.get()) is not None:
            packet, result = item
            if result.set_running_or_notify_cancel():
                try:
                    result.set_result(self._dev.send_feature_report(packet))
                except Exception as exc:
                    result.set_exception(exc)
        self._dev.close()

    def _write_feature(self, report: bytes) -> None:
        if self._feature_thread is None:
            worker = threading.Thread(target=self._feature_loop, name="neos75-feature", daemon=True)
            worker.start()
            self._feature_thread = worker
        packet = bytes([c.REPORT_ID]) + report
        result: Future[int] = Future()
        self._feature_queue.put((packet, result))
        try:
            written = result.result(_FEATURE_TIMEOUT_S)
        except FutureTimeout as exc:
            result.cancel()
            self._feature_error = TimeoutError("HID Feature write timed out")
            self._wake_readers()
            raise self._feature_error from exc
        if written != len(packet):
            raise OSError(f"HID short/failed Feature write: {written}/{len(packet)}")

    def _close_device(self) -> None:
        if self._feature_thread is None:
            self._dev.close()
        else:
            self._feature_queue.put(None)
            if self._feature_error is None:
                self._feature_thread.join(_FEATURE_TIMEOUT_S)


def enumerate_screens() -> list[ScreenInterface]:
    """All matching screen interfaces, with opaque paths in the backend's native representation."""
    return _enumerate_screens(_hidapi())


def _enumerate_screens(hid: ModuleType | None) -> list[ScreenInterface]:
    if hid is not None:
        screens: dict[bytes | str, ScreenInterface] = {}
        for entry in hid.enumerate(c.VID, c.PID):
            if (entry.get("usage_page"), entry.get("usage")) != (c.USAGE_PAGE, c.USAGE):
                continue
            path = entry["path"]
            if path not in screens:
                screens[path] = ScreenInterface(path, entry.get("serial_number"), c.USAGE_PAGE, c.USAGE,
                                                entry.get("interface_number"))
        return list(screens.values())
    if sys.platform == "win32":
        from ._win32 import enumerate_screens as win_screens
        return win_screens()
    return []


def _select_screen(screens: Iterable[ScreenInterface], path: bytes | str | None = None) -> ScreenInterface:
    for screen in screens:
        if path is None or os.fsencode(screen.path) == os.fsencode(path):
            return screen
    raise DeviceNotFound("no AULA Neos75 screen interface found")


def open_transport(path: bytes | str | None = None, *, exclusive_windows: bool = False) -> Transport:
    """Open a verified interface. Windows Page 5 uploads must exclude other HID writers."""
    from .service.paths import remaining_reboot_silence
    if remaining_reboot_silence() > 0:
        raise DeviceNotFound("屏幕处于重启静默期，请稍后重试")
    hid = _hidapi()
    if sys.platform != "win32" and hid is None:
        raise DeviceNotFound("the hidapi package is not installed")
    screen = _select_screen(_enumerate_screens(hid), path)
    if exclusive_windows and sys.platform == "win32":
        from ._win32 import WindowsTransport
        return WindowsTransport(os.fsdecode(screen.path), exclusive=True)
    if hid is not None:
        if sys.platform == "win32" and os.fsencode(screen.path).lower().startswith(b"\\\\?\\hid#"):
            from ._win32 import WindowsTransport, path_supports_dual_hid
            native = os.fsdecode(screen.path)
            if path_supports_dual_hid(native):
                return WindowsTransport(native)
        return HidapiTransport(hid, screen.path)
    from ._win32 import WindowsTransport
    return WindowsTransport(os.fsdecode(screen.path))


def screen_present() -> bool:
    """Whether the screen interface is enumerated. Sends nothing."""
    return bool(enumerate_screens())


class MockTransport(Transport):
    """In-memory transport for tests.

    `written` records every report that passed the allow-list. `responder` receives each written report
    and returns the reports to queue as replies; `inject` queues a report at any time (for async events).
    """

    def __init__(self, responder: Callable[[bytes], Iterable[bytes]] | None = None) -> None:
        super().__init__()
        self.written: list[bytes] = []
        self._responder = responder
        self._lost: OSError | None = None

    @property
    def lost(self) -> OSError | None:
        return self._lost

    def disconnect(self) -> None:
        """Act as if the device went away: every later write raises DeviceLost."""
        self._lost = OSError("device disconnected")
        self._wake_readers()

    def _write_report(self, report: bytes) -> None:
        self.written.append(report)
        if self._responder is not None:
            for reply in self._responder(report):
                self.inject(reply)

    def inject(self, report: bytes) -> None:
        self._deliver(report)
