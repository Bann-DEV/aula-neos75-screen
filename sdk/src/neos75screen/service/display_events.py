"""Listen to the interactive session's display power state, independent of knob remapping."""
from __future__ import annotations

import ctypes as ct
import sys
import threading
from collections.abc import Callable
from uuid import UUID


def watch_displays(stopped: threading.Event, notify: Callable[[bool], None]) -> None:
    if sys.platform == "darwin":
        from ..live import platform_mac
        platform_mac.watch_displays(stopped, notify)
        return
    if sys.platform != "win32":
        raise OSError("当前系统不支持显示器联动")
    from ctypes import wintypes as w
    user = ct.WinDLL("user32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    ptr = ct.c_void_p

    def bind(lib, name, result, *args):
        function = getattr(lib, name)
        function.restype, function.argtypes = result, args
        return function

    proc = ct.WINFUNCTYPE(ct.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    class WindowClass(ct.Structure):
        _fields_ = [("style", w.UINT), ("proc", proc), ("class_extra", ct.c_int), ("extra", ct.c_int),
                    ("instance", w.HINSTANCE), ("icon", ptr), ("cursor", ptr), ("background", ptr),
                    ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]

    default = bind(user, "DefWindowProcW", ct.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                  ct.c_int, ct.c_int, ct.c_int, ct.c_int, w.HWND, w.HMENU, w.HINSTANCE, ptr)
    subscribe = bind(user, "RegisterPowerSettingNotification", w.HANDLE, w.HANDLE, ptr, w.DWORD)
    peek = bind(user, "PeekMessageW", w.BOOL, ct.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
    dispatch = bind(user, "DispatchMessageW", ct.c_ssize_t, ct.POINTER(w.MSG))
    wait = bind(user, "MsgWaitForMultipleObjects", w.DWORD, w.DWORD, ptr, w.BOOL, w.DWORD, w.DWORD)
    setting = UUID("2B84C20E-AD23-4DDF-93DB-05FFBD7EFCA5").bytes_le  # GUID_SESSION_DISPLAY_STATUS

    @proc
    def handler(hwnd, msg, kind, payload):
        if msg == 0x218 and kind == 0x8013 and payload:  # WM_POWERBROADCAST / PBT_POWERSETTINGCHANGE
            if ct.string_at(payload, 16) == setting and w.DWORD.from_address(payload + 16).value == 4:
                state = w.DWORD.from_address(payload + 20).value
                if state in (0, 1, 2):  # dimmed still counts as on
                    notify(state == 0)
            return 1
        return default(hwnd, msg, kind, payload)

    instance = bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)(None)
    name = f"Neos75Display{threading.get_ident()}"
    wc = WindowClass(0, handler, 0, 0, instance, None, None, None, None, name)
    if not bind(user, "RegisterClassW", w.ATOM, ptr)(ct.byref(wc)):
        raise ct.WinError(ct.get_last_error())
    hwnd = token = None
    try:
        hwnd = create(0, name, None, 0, 0, 0, 0, 0, -3, None, instance, None)  # HWND_MESSAGE
        if not hwnd:
            raise ct.WinError(ct.get_last_error())
        token = subscribe(hwnd, ct.create_string_buffer(setting), 0)
        if not token:
            raise ct.WinError(ct.get_last_error())
        msg = w.MSG()
        while not stopped.is_set():
            while peek(ct.byref(msg), None, 0, 0, 1):
                dispatch(ct.byref(msg))
            wait(0, None, False, 500, 0x4FF)
    finally:
        if token:
            bind(user, "UnregisterPowerSettingNotification", w.BOOL, w.HANDLE)(token)
        if hwnd:
            bind(user, "DestroyWindow", w.BOOL, w.HWND)(hwnd)
        bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)(name, instance)
