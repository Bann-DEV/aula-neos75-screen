"""WinUSB descriptor and loader checks. Never open real device handles."""
import ctypes as ct
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hwtest import bulk_winusb as win


@pytest.mark.parametrize("vid,mi,num,valid", [
    ("5542", "01", 1, True), ("5542", "00", 1, False), ("1ea7", "01", 1, False),
    ("5542", "01", 0, False), ("5542", "01", 2, False)])
def test_exactly_one_present_interface(monkeypatch, vid, mi, num, valid):
    path = f"\\\\?\\usb#vid_{vid}&pid_0001&mi_{mi}#example#{win.INTERFACE_GUID}"
    data = (path + "\0") * num + "\0"

    def size(n, *args):
        n._obj.value = len(data)
        return 0

    def listing(guid, unused, paths, *args):
        assert guid.raw[:16] == win.UUID(win.INTERFACE_GUID).bytes_le
        paths[:] = data
        return 0

    cfg = SimpleNamespace(CM_Get_Device_Interface_List_SizeW=size, CM_Get_Device_Interface_ListW=listing)
    monkeypatch.setattr(ct, "WinDLL", lambda *a, **k: cfg, raising=False)
    if valid:
        assert win._interface_path() == path
    else:
        with pytest.raises(RuntimeError):
            win._interface_path()


@pytest.mark.parametrize("fault", [None, "interface", "address", "packet", "type", "short"])
def test_descriptor_guard_and_resource_cleanup(monkeypatch, fault):
    kernel = Mock()
    kernel.CreateFileW.return_value = 73
    syscalls = SimpleNamespace(_k32=kernel, _GENERIC_RW=0, _OPEN_EXISTING=3,
                               _FILE_FLAG_OVERLAPPED=1, _INVALID_HANDLE=-1)
    monkeypatch.setitem(sys.modules, "neos75screen._win32", syscalls)
    monkeypatch.setattr(win, "_interface_path", lambda: "fake")

    def query(h, alt, desc):
        desc[:] = bytes.fromhex("09 04 01 00 01 ff 00 00 00")
        if fault == "interface":
            desc[2] = 0
        return True

    def pipe(h, alt, idx, p):
        p._obj.PipeType = 3 if fault == "type" else 2
        p._obj.PipeId = 0x83 if fault == "address" else 3
        p._obj.MaximumPacketSize = 512 if fault == "packet" else 64
        return True

    def write(h, addr, data, size, written, ov):
        assert addr == 3 and len(data) == size == 64 and ov is None
        written._obj.value = 63 if fault == "short" else 64
        return True

    lib = Mock()
    lib.WinUsb_QueryInterfaceSettings = query
    lib.WinUsb_QueryPipe = pipe
    lib.WinUsb_WritePipe.side_effect = write
    monkeypatch.setattr(ct, "WinDLL", lambda *a, **k: lib, raising=False)
    if fault in (None, "short"):
        with win.open_bulk() as send:
            for n in (0, 63, 65, 65600):
                with pytest.raises(ValueError):
                    send(bytes(n))
            if fault:
                with pytest.raises(OSError):
                    send(bytes(64))
            else:
                send(bytes(64))
        lib.WinUsb_WritePipe.assert_called_once()
    else:
        with pytest.raises(RuntimeError), win.open_bulk():
            pytest.fail("invalid interface reached write")
        lib.WinUsb_WritePipe.assert_not_called()
    lib.WinUsb_Free.assert_called_once()
    kernel.CloseHandle.assert_called_once_with(73)
