"""Exercise the native loop with in-process Win32 stubs, never open HID or send OS requests."""
from __future__ import annotations

import ctypes
from pathlib import Path
import shutil
import struct
import sys

import pytest

from neos75screen.protocol import build_realtime

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hwtest import ep0_native


@pytest.mark.parametrize("mode,depth", [("hidd", 2), ("other", 1), ("ioctl", 0), ("ioctl", 3), ("ioctl", 16)])
def test_native_modes(mode, depth):
    with pytest.raises(ValueError):
        ep0_native.NativeSender(1, mode, depth)


@pytest.mark.parametrize("feature,size", [
    (False, 2048), (True, 64), (True, 1025), (True, 2047), (True, 2049), (True, 2048.0), (1, 1024),
])
def test_native_rejects_wrong_report_width(feature, size):
    with pytest.raises(ValueError):
        ep0_native.NativeSender(1, feature=feature, feature_bytes=size)


_STUB = r"""
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <winioctl.h>
#include <hidclass.h>
#include <hidsdi.h>
#include <stdint.h>
static int submitted, done, peak, canceled, drained;
__declspec(dllexport) int stats(void) { return peak * 10000 + canceled * 100 + drained; }
static BOOL accept(BYTE *packet, DWORD length, int feature) {
    int blocks = packet[20];
    if (length != 1 + blocks * 64 || packet[0] || (blocks != 1) != feature) {
        SetLastError(ERROR_INVALID_DATA);
        return FALSE;
    }
    for (int i = 0; i < blocks; ++i) {
        uint32_t seq;
        memcpy(&seq, packet + 15 + 64 * i, 4);
        if (seq != 2048 + submitted * blocks + i) { SetLastError(ERROR_INVALID_DATA); return FALSE; }
    }
    submitted++;
    return TRUE;
}
static BOOL issue(BYTE *packet, DWORD length, DWORD code, OVERLAPPED *ov) {
    if (!ov->hEvent || (code != IOCTL_HID_SET_OUTPUT_REPORT && code != IOCTL_HID_SET_FEATURE)
            || !accept(packet, length, code == IOCTL_HID_SET_FEATURE)) return FALSE;
    ov->Pointer = packet;
    if (submitted - done > peak) peak = submitted - done;
    SetLastError(ERROR_IO_PENDING);
    return FALSE;
}
static BOOL finish(OVERLAPPED *ov) {
    BYTE *p = ov->Pointer;
    uint32_t seq;
    memcpy(&seq, p + 15, 4);
    if (p[19] == 1) { SetLastError(WAIT_TIMEOUT); return FALSE; }
    if (seq != 2048 + done++ * p[20]) { SetLastError(ERROR_INVALID_DATA); return FALSE; }
    return TRUE;
}
#define HidD_SetOutputReport(h,p,n) accept(p,n,0)
#define HidD_SetFeature(h,p,n) accept(p,n,1)
#define DeviceIoControl(h,code,p,n,o,b,r,ov) issue(p,n,code,ov)
#define GetOverlappedResultEx(h,ov,r,ms,a) finish(ov)
#define CancelIoEx(h,ov) (++canceled)
#define GetOverlappedResult(h,ov,r,b) (++drained)
"""


@pytest.mark.skipif(sys.platform != "win32" or not (shutil.which("clang") or shutil.which("gcc")),
                    reason="requires a Windows C compiler")
@pytest.mark.parametrize("blocks,options", [
    (1, {}), (16, {"feature": True}), (32, {"feature": True, "feature_bytes": 2048}),
])
def test_native_preserves_order_depth_and_drains_on_timeout(monkeypatch, tmp_path, blocks, options):
    source = Path(ep0_native.__file__).with_suffix(".c")
    stub = tmp_path / "stub.c"
    stub.write_text(_STUB + f'\n#include "{source.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setattr(ep0_native, "__file__", str(stub))
    library_path = ep0_native._build(tmp_path)
    monkeypatch.setattr(ep0_native, "_build", lambda _: library_path)
    load = ctypes.CDLL
    libraries = []

    def record(path):
        libraries.append(load(path))
        return libraries[-1]

    monkeypatch.setattr(ctypes, "CDLL", record)

    def packets(stall=False):
        payload = bytes([stall, blocks]) + bytes(43)
        return [build_realtime(11, b"E0B1" + struct.pack("<II", 123, i + 2048) + payload)
                for i in range(19 * blocks)]

    for mode, depth in (("hidd", 1), ("ioctl", 1), ("ioctl", 2), ("ioctl", 4), ("ioctl", 8)):
        with ep0_native.NativeSender(1, mode, depth, **options) as sender:
            if blocks > 1:
                for length in (blocks - 1, blocks + 1):
                    with pytest.raises(ValueError):
                        sender.send(packets()[:length])
                with pytest.raises(OSError):
                    sender.send(packets()[blocks // 2:blocks + blocks // 2])
            malformed = packets()
            malformed[-1] = malformed[0]
            with pytest.raises(OSError) as err:
                sender.send(malformed)
            assert err.value.completed == 0
            elapsed, latency = sender.send(packets())
            assert len(latency) == 19 and elapsed >= max(latency)
            assert libraries[-1].stats() == (depth * 10000 if mode == "ioctl" else 0)
    with ep0_native.NativeSender(1, "ioctl", 4, **options) as sender:
        with pytest.raises(OSError) as err:
            sender.send(packets(stall=True))
        assert err.value.winerror == 258 and err.value.completed == 0
        assert libraries[-1].stats() == 40404
