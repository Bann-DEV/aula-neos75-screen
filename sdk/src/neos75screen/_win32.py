"""Windows ctypes HID transport for dual HID and as a fallback when hidapi is unavailable.

Opens the device shared by default (read and write) with overlapped I/O. Interfaces are listed from the registry;
each candidate is opened with zero access only to read its HID caps (usage page and usage).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import os
import winreg
from collections.abc import Iterator

from . import constants as c
from .errors import DeviceNotFound
from .transport import ReaderThread, ScreenInterface, Transport, _select_screen

_GENERIC_RW = 0x80000000 | 0x40000000
_FILE_SHARE_RW = 0x00000003
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_WAIT_OBJECT_0 = 0
_HIDP_STATUS_SUCCESS = 0x00110000
_HID_GUID = "{4d1e55b2-f16f-11cf-88cb-001111000030}"
_REPORT_LEN = c.REPORT_SIZE + 1  # report ID + 64 bytes
_WRITE_TIMEOUT_MS = 2000
_ERROR_OPERATION_ABORTED = 995
_ERROR_IO_PENDING = 997
_IOCTL_HID_SET_FEATURE = (0x0B << 16) | (100 << 2) | 1  # hidclass.h HID_IN_CTL_CODE(100)


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", w.DWORD), ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]


class _HidpCaps(ctypes.Structure):
    _fields_ = [("Usage", w.USHORT), ("UsagePage", w.USHORT), ("InputReportByteLength", w.USHORT),
                ("OutputReportByteLength", w.USHORT), ("FeatureReportByteLength", w.USHORT),
                ("Reserved", w.USHORT * 17), ("Counts", w.USHORT * 10)]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = w.HANDLE
_k32.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
_k32.CreateEventW.restype = w.HANDLE
_k32.CreateEventW.argtypes = [w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR]
_k32.CloseHandle.argtypes = [w.HANDLE]
_k32.ResetEvent.argtypes = [w.HANDLE]
_k32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
_k32.CancelIoEx.argtypes = [w.HANDLE, w.LPVOID]
_k32.WriteFile.argtypes = [w.HANDLE, w.LPCVOID, w.DWORD, w.LPVOID, ctypes.POINTER(_Overlapped)]
_k32.ReadFile.argtypes = [w.HANDLE, w.LPVOID, w.DWORD, w.LPVOID, ctypes.POINTER(_Overlapped)]
_k32.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, w.LPCVOID, w.DWORD, w.LPVOID, w.DWORD,
                                 w.LPVOID, ctypes.POINTER(_Overlapped)]
_k32.GetOverlappedResult.argtypes = [w.HANDLE, ctypes.POINTER(_Overlapped), ctypes.POINTER(w.DWORD), w.BOOL]

_hid = ctypes.WinDLL("hid", use_last_error=True)
_hid.HidD_GetPreparsedData.restype = ctypes.c_ubyte
_hid.HidD_GetPreparsedData.argtypes = [w.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
_hid.HidD_FreePreparsedData.restype = ctypes.c_ubyte
_hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
_hid.HidP_GetCaps.restype = ctypes.c_long
_hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HidpCaps)]


def _interface_paths() -> Iterator[str]:
    """Device interface paths of VID 5542 / PID 0001 from the registry (no handle is opened)."""
    root = rf"SYSTEM\CurrentControlSet\Control\DeviceClasses\{_HID_GUID}"
    needle = f"VID_{c.VID:04X}&PID_{c.PID:04X}"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as key:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(key, index)
            except OSError:
                return
            index += 1
            if needle in name.upper():
                yield "\\\\?\\" + name[4:]


def _caps(handle: int) -> _HidpCaps | None:
    data = ctypes.c_void_p()
    if not _hid.HidD_GetPreparsedData(handle, ctypes.byref(data)):
        return None
    try:
        caps = _HidpCaps()
        return caps if _hid.HidP_GetCaps(data, ctypes.byref(caps)) == _HIDP_STATUS_SUCCESS else None
    finally:
        _hid.HidD_FreePreparsedData(data)


def _path_caps(path: str) -> _HidpCaps | None:
    """Query the OS descriptor using a temporary zero-access handle only."""
    handle = _k32.CreateFileW(path, 0, _FILE_SHARE_RW, None, _OPEN_EXISTING, 0, None)
    if handle in (None, _INVALID_HANDLE):
        return None
    try:
        return _caps(handle)
    finally:
        _k32.CloseHandle(handle)


def _usage(path: str) -> tuple[int, int] | None:
    caps = _path_caps(path)
    return (caps.UsagePage, caps.Usage) if caps is not None else None


def _dual_caps(caps: _HidpCaps | None) -> bool:
    return (caps is not None and (caps.UsagePage, caps.Usage) == (c.USAGE_PAGE, c.USAGE)
            and caps.InputReportByteLength == caps.OutputReportByteLength == _REPORT_LEN
            and caps.FeatureReportByteLength == c.DUAL_FEATURE_BYTES + 1)


def path_supports_dual_hid(path: str) -> bool:
    try:
        return _dual_caps(_path_caps(path))
    except Exception:
        return False


def _finish_io(handle: int, ov: _Overlapped, timeout_ms: int) -> int | None:
    """Bytes transferred by an overlapped operation, or None (I/O cancelled after the timeout). Raises OSError
    when the I/O failed (the device went away)."""
    if _k32.WaitForSingleObject(ov.hEvent, timeout_ms) != _WAIT_OBJECT_0:
        _k32.CancelIoEx(handle, ctypes.byref(ov))
    count = w.DWORD(0)
    # Wait for completion either way: the buffer and OVERLAPPED must stay valid until the I/O ends.
    if not _k32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(count), True):
        error = ctypes.get_last_error()
        if error == _ERROR_OPERATION_ABORTED:
            return None
        raise ctypes.WinError(error)
    return count.value


def _start_io(ok: int) -> None:
    """Raise if ReadFile/WriteFile failed at once instead of starting (the device went away)."""
    if not ok and (error := ctypes.get_last_error()) != _ERROR_IO_PENDING:
        raise ctypes.WinError(error)


def enumerate_screens() -> list[ScreenInterface]:
    return [ScreenInterface(path, None, c.USAGE_PAGE, c.USAGE, None)
            for path in _interface_paths() if _usage(path) == (c.USAGE_PAGE, c.USAGE)]


class WindowsTransport(Transport):
    def __init__(self, path: str, *, exclusive: bool = False) -> None:
        super().__init__()
        handle = _k32.CreateFileW(path, _GENERIC_RW, 0 if exclusive else _FILE_SHARE_RW, None, _OPEN_EXISTING,
                                  _FILE_FLAG_OVERLAPPED, None)
        if handle in (None, _INVALID_HANDLE):
            error = ctypes.get_last_error()
            if exclusive and error == 32:  # ERROR_SHARING_VIOLATION
                raise DeviceNotFound("屏幕正被其他程序占用，请完全退出 Aula Hub 等屏幕工具后再试。")
            raise DeviceNotFound(f"cannot open the screen interface (error {error})")
        self._handle = handle
        self._read_event = _k32.CreateEventW(None, True, False, None)
        self._write_event = _k32.CreateEventW(None, True, False, None)
        self._feature_event = None
        self._read_buf = ctypes.create_string_buffer(_REPORT_LEN)
        self._reader = ReaderThread(self._read_raw, self._deliver, self._wake_readers)
        self._reader.start()

    @staticmethod
    def find_path() -> str:
        return os.fsdecode(_select_screen(enumerate_screens()).path)

    def _read_raw(self, timeout_ms: int) -> bytes | None:
        ov = _Overlapped(hEvent=self._read_event)
        _k32.ResetEvent(self._read_event)
        _start_io(_k32.ReadFile(self._handle, self._read_buf, _REPORT_LEN, None, ctypes.byref(ov)))
        count = _finish_io(self._handle, ov, timeout_ms)
        return self._read_buf.raw[1:count] if count else None

    def _write_report(self, report: bytes) -> None:
        ov = _Overlapped(hEvent=self._write_event)
        _k32.ResetEvent(self._write_event)
        data = bytes([c.REPORT_ID]) + report
        _start_io(_k32.WriteFile(self._handle, data, _REPORT_LEN, None, ctypes.byref(ov)))
        count = _finish_io(self._handle, ov, _WRITE_TIMEOUT_MS)
        if count is None:
            raise TimeoutError(f"HID Output write timed out or was cancelled ({_WRITE_TIMEOUT_MS} ms)")
        if count != _REPORT_LEN:
            raise OSError(f"HID Output short write ({count}/{_REPORT_LEN} bytes)")

    def supports_dual_hid(self) -> bool:
        with self._feature_lock:
            try:
                self._ready()
                return _dual_caps(_caps(self._handle))
            except Exception:
                return False

    def _write_feature(self, report: bytes) -> None:
        if not self._feature_event:
            self._feature_event = _k32.CreateEventW(None, True, False, None)
            if not self._feature_event:
                raise ctypes.WinError(ctypes.get_last_error())
        ov = _Overlapped(hEvent=self._feature_event)
        if not _k32.ResetEvent(self._feature_event):
            raise ctypes.WinError(ctypes.get_last_error())
        packet = bytes([c.REPORT_ID]) + report
        _start_io(_k32.DeviceIoControl(self._handle, _IOCTL_HID_SET_FEATURE, packet, len(packet),
                                       None, 0, None, ctypes.byref(ov)))
        # This IOCTL has no output buffer. Zero output bytes is a successful completion.
        if _finish_io(self._handle, ov, _WRITE_TIMEOUT_MS) is None:
            raise TimeoutError("HID Feature write timed out")

    def _close_device(self) -> None:
        if self._feature_event:
            _k32.CloseHandle(self._feature_event)
        for handle in (self._read_event, self._write_event, self._handle):
            _k32.CloseHandle(handle)
