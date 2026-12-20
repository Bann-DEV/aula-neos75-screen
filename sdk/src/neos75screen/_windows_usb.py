"""Read-only Windows PnP diagnostics. Never open USB interfaces or use cached devices."""
from __future__ import annotations

import sys

from .constants import PID, VID


def present_usb_nodes(device_id: str):
    """Return cfgmgr32 and exact, present physical instances (no composite children)."""
    import ctypes
    from ctypes import wintypes as w

    cm = ctypes.WinDLL('cfgmgr32')
    cm.CM_Get_Device_ID_List_SizeW.argtypes = [w.PULONG, w.LPCWSTR, w.ULONG]
    cm.CM_Get_Device_ID_ListW.argtypes = [w.LPCWSTR, w.LPWSTR, w.ULONG, w.ULONG]
    flags = 0x0001 | 0x0100  # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
    size = w.ULONG()
    for _ in range(3):
        rc = cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), device_id, flags)
        if rc:
            raise OSError(f'CM_Get_Device_ID_List_SizeW: CONFIGRET {rc:#x}')
        buf = ctypes.create_unicode_buffer(size.value)
        rc = cm.CM_Get_Device_ID_ListW(device_id, buf, size.value, flags)
        if rc != 0x1A:  # CR_BUFFER_SMALL: PnP changed between size and list
            break
    if rc:
        raise OSError(f'CM_Get_Device_ID_ListW: CONFIGRET {rc:#x}')
    return cm, [s for s in buf[:].split('\0') if s.upper().startswith(device_id + '\\')]


def _service(instance: str) -> str:
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf'SYSTEM\CurrentControlSet\Enum\{instance}') as key:
        return winreg.QueryValueEx(key, 'Service')[0]


def screen_driver_mismatch() -> str | None:
    """Only diagnose a known replacement on the normal screen, never a WinUSB child or DFU."""
    if sys.platform != 'win32':
        return None
    try:
        _, ids = present_usb_nodes(rf'USB\VID_{VID:04X}&PID_{PID:04X}')
        if len(ids) == 1:
            driver = _service(ids[0]).casefold()
            return {'winusb': 'WinUSB', 'libusbk': 'libusbK', 'libusb0': 'libusb0'}.get(driver)
    except OSError:
        pass  # Optional diagnosis must not break discovery on removal or access denied.
    return None
