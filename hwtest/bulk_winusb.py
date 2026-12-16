"""Windows composite IF1. Only the local experimental WinUSB interface GUID is opened."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as w
from contextlib import contextmanager
from uuid import UUID

INTERFACE_GUID = "{C20F1463-1489-4514-A36E-7F4AC2194CD8}"
_DEVICE = "\\\\?\\usb#vid_5542&pid_0001&mi_01#"
_PIPE = 3


class PipeInfo(ct.Structure):
    _fields_ = [("PipeType", ct.c_int), ("PipeId", ct.c_ubyte), ("MaximumPacketSize", ct.c_ushort),
                ("Interval", ct.c_ubyte)]


def _bind(lib, name, *args, result=w.BOOL):
    fn = getattr(lib, name)
    fn.argtypes = args
    fn.restype = result
    return fn


def _interface_path():
    cfg = ct.WinDLL("cfgmgr32")
    guid = ct.create_string_buffer(UUID(INTERFACE_GUID).bytes_le)
    get_size = _bind(cfg, "CM_Get_Device_Interface_List_SizeW", ct.POINTER(w.ULONG), w.LPCVOID,
                     w.LPCWSTR, w.ULONG, result=w.ULONG)
    get_list = _bind(cfg, "CM_Get_Device_Interface_ListW", w.LPCVOID, w.LPCWSTR, w.LPWSTR,
                     w.ULONG, w.ULONG, result=w.ULONG)
    n = w.ULONG()
    if get_size(ct.byref(n), guid, None, 0) or not 0 < n.value < 65536:
        raise OSError("无法查询 WinUSB 接口")
    paths = ct.create_unicode_buffer(n.value)
    if get_list(guid, None, paths, n, 0):
        raise OSError("无法列出 WinUSB 接口")
    matches = [p for p in paths[:].split("\0") if p.lower().startswith(_DEVICE)
               and p.lower().endswith("#" + INTERFACE_GUID.lower())]
    if len(matches) != 1:
        raise RuntimeError(f"需要唯一的屏幕 WinUSB 接口 MI_01，系统报告 {len(matches)} 个")
    return matches[0]


def _validate(interface, pipe):
    # USB_INTERFACE_DESCRIPTOR with no extra alternate setting or pipes.
    if (bytes(interface) != bytes.fromhex("09 04 01 00 01 ff 00 00 00")
            or (pipe.PipeType, pipe.PipeId, pipe.MaximumPacketSize) != (2, _PIPE, 64)):
        raise RuntimeError("WinUSB 接口与实验固件的 EP3 Bulk OUT 不匹配")


@contextmanager
def open_bulk():
    from neos75screen._win32 import _k32, _GENERIC_RW, _OPEN_EXISTING, _FILE_FLAG_OVERLAPPED, _INVALID_HANDLE

    api = ct.WinDLL("winusb", use_last_error=True)
    init = _bind(api, "WinUsb_Initialize", w.HANDLE, ct.POINTER(w.HANDLE))
    free = _bind(api, "WinUsb_Free", w.HANDLE)
    query = _bind(api, "WinUsb_QueryInterfaceSettings", w.HANDLE, ct.c_ubyte, w.LPVOID)
    get_pipe = _bind(api, "WinUsb_QueryPipe", w.HANDLE, ct.c_ubyte, ct.c_ubyte, ct.POINTER(PipeInfo))
    policy = _bind(api, "WinUsb_SetPipePolicy", w.HANDLE, ct.c_ubyte, w.ULONG, w.ULONG, w.LPVOID)
    write = _bind(api, "WinUsb_WritePipe", w.HANDLE, ct.c_ubyte, w.LPCVOID, w.ULONG,
                  ct.POINTER(w.ULONG), w.LPVOID)
    file = _k32.CreateFileW(_interface_path(), _GENERIC_RW, 0, None, _OPEN_EXISTING, _FILE_FLAG_OVERLAPPED, None)
    if file in (None, _INVALID_HANDLE):
        raise ct.WinError(ct.get_last_error())
    try:
        handle = w.HANDLE()
        if not init(file, ct.byref(handle)):
            raise ct.WinError(ct.get_last_error())
        try:
            interface, pipe = (ct.c_ubyte * 9)(), PipeInfo()
            if not query(handle, 0, interface) or not get_pipe(handle, 0, 0, ct.byref(pipe)):
                raise ct.WinError(ct.get_last_error())
            _validate(interface, pipe)
            timeout = w.ULONG(2000)
            if not policy(handle, _PIPE, 3, ct.sizeof(timeout), ct.byref(timeout)):  # PIPE_TRANSFER_TIMEOUT
                raise ct.WinError(ct.get_last_error())

            def send(batch):
                if not 64 <= len(batch) <= 65536 or len(batch) % 64:
                    raise ValueError("无效的 Bulk 传输长度")
                actual = w.ULONG()
                if not write(handle, _PIPE, batch, len(batch), ct.byref(actual), None):
                    raise ct.WinError(ct.get_last_error())
                if actual.value != len(batch):
                    raise OSError(f"WinUSB 只写入 {actual.value}/{len(batch)} B")
            yield send
        finally:
            free(handle)
    finally:
        _k32.CloseHandle(file)
