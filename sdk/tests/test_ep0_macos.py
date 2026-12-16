"""Offline only. Neither the reader thread nor the service or real USB libraries are started."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as ct
from pathlib import Path
import plistlib
import struct
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import zlib

import pytest

from fake_device import FakeScreen, a5
from neos75screen import MockTransport

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hwtest import bench_ep0 as bench, ep0_macos as mac


_PATH = b"DevSrvsID:12345"
_SESSION = 0x100000004


def _descriptor(size):
    return bytes.fromhex("06 60 ff 09 61 a1 01 09 62 15 00 26 ff 00 95 40 75 08 81 02 09 03 "
                         "75 08 91 02 09 04 96") + size.to_bytes(2, "little") + bytes.fromhex("b1 02 c0")


@pytest.mark.parametrize("exclusive,count,interface,ok", [
    (0, 1, 0, False), (1, 0, 0, False), (1, 2, 0, False), (1, 1, 1, False), (1, 1, 0, True),
])
def test_only_one_exclusive_screen(monkeypatch, exclusive, count, interface, ok):
    hid = SimpleNamespace(__file__="mock", device=Mock())
    screen = SimpleNamespace(path=_PATH, interface_number=interface)
    monkeypatch.setattr(mac, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mac.transport, "_hidapi", lambda: hid)
    monkeypatch.setattr(mac.transport, "_enumerate_screens", lambda _: [screen] * count)
    monkeypatch.setattr(mac.ct, "CDLL", lambda _: SimpleNamespace(hid_darwin_get_open_exclusive=lambda: exclusive))
    if ok:
        assert mac._screen() == (hid, _PATH)
    else:
        with pytest.raises(RuntimeError):
            mac._screen()
    hid.device.assert_not_called()


@pytest.mark.parametrize("options", [bench.Options("early"), bench.Options("dual"), bench.Options("output"),
                                     bench.Options("feature", "ioctl"), bench.Options("feature", "hidd")])
def test_unsupported_senders_rejected_before_hid(monkeypatch, options):
    monkeypatch.setattr(mac, "_screen", pytest.fail)
    pipe = Mock()
    mac.worker((1,), pipe, options, pytest.fail)
    assert not pipe.send.call_args.args[0]["ok"]


def _worker(monkeypatch, mode, *, width=1024, fault=None):
    screen = FakeScreen(profile="v5")
    if fault != "no_lab":
        screen.flags2 |= 0xC0
    if (width == 2048) != (fault == "stale_caps"):
        screen.flags2 |= 0x100
    if mode == "bulk":
        screen.flags2 |= 0x200
    data, side, usb = bytearray(), bytearray(), []

    def interrupt(packet):
        if packet[5] == 1:
            return screen(packet)
        if packet[5] == 12:
            side.extend(packet)
            return []
        assert packet[5] == 10
        op, cookie, count = struct.unpack_from("<BII", packet, 10)
        if op:
            data.clear()
            side.clear()
        body = struct.pack("<BB4s7I", 0, op, b"E0B1", cookie, count, len(data) // 64, 0, zlib.crc32(data), 1, 2)
        if mode in ("ep2", "feature-dual"):
            body += struct.pack("<3I", len(side) // 64, 0, zlib.crc32(side))
        return [a5(0x3B, b"\x0a" + body)]

    @contextmanager
    def bulk(path):
        assert path == _PATH and t.written[-1][10] == 8
        usb.append("open")

        def write(packet):
            data.extend(packet)
            usb.append(len(packet))

        yield write
        usb.append("close")

    def feature(packet):
        assert len(packet) == width + 1 and packet[0] == 0 and packet[1:3] == b"\xa5\x3b"
        data.extend(packet[1:])
        return len(packet) - int(fault == "short")

    t = MockTransport(interrupt)
    t._dev = SimpleNamespace(get_report_descriptor=Mock(return_value=_descriptor(width)),
                             send_feature_report=Mock(side_effect=feature))
    monkeypatch.setattr(mac, "_screen", lambda: ("mock", _PATH))
    monkeypatch.setattr(mac, "_bulk", bulk)
    opened = Mock(return_value=t)
    monkeypatch.setattr(mac.transport, "HidapiTransport", opened)
    pipe = Mock()
    counts = (1, 48) if mode == "bulk" else (1,)
    mac.worker(counts, pipe, bench.Options(mode, "precheck", bulk_blocks=32), bench.run_benchmark)
    opened.assert_called_once_with("mock", _PATH)
    assert t._closed
    return t, usb, pipe.send.call_args.args[0]


@pytest.mark.parametrize("mode,width", [
    ("feature", 1024), ("feature", 2048), ("feature-late", 1024), ("feature-late", 2048), ("feature-dual", 2048),
])
@pytest.mark.parametrize("fault", [None, "stale_caps", "short"])
def test_one_id_zero_feature_per_checked_batch(monkeypatch, width, mode, fault):
    t, usb, result = _worker(monkeypatch, mode, width=width, fault=fault)
    assert result["ok"] == (fault is None) and not usb
    if fault == "stale_caps":
        t._dev.send_feature_report.assert_not_called()
    else:
        t._dev.send_feature_report.assert_called_once()
        assert t.written[-1][10] == 0
        if not fault:
            assert result["rounds"][0]["seen"] == width // 64


@pytest.mark.parametrize("width", [0, 1023, 1025, 2047, 2049])
def test_unrecognised_feature_descriptor_rejected_before_hello(monkeypatch, width):
    t, _, result = _worker(monkeypatch, "feature", width=width)
    assert not result["ok"] and not t.written
    t._dev.send_feature_report.assert_not_called()


def test_ep2_only_uses_guarded_transport(monkeypatch):
    t, usb, result = _worker(monkeypatch, "ep2")
    assert result["ok"] and not usb and [packet[5] for packet in t.written] == [1, 10, 12, 10]
    t._dev.get_report_descriptor.assert_not_called()
    t._dev.send_feature_report.assert_not_called()


def test_bulk_opens_only_on_first_checked_batch(monkeypatch):
    t, usb, result = _worker(monkeypatch, "bulk", width=2048)
    assert result["ok"] and usb == ["open", 64, 2048, 1024, "close"]
    assert result["rounds"][-1]["seen"] == 48
    t._dev.send_feature_report.assert_not_called()


@pytest.mark.parametrize("mode", ["feature", "ep2", "bulk"])
def test_no_usb_access_before_verified_hello(monkeypatch, mode):
    t, usb, result = _worker(monkeypatch, mode, width=2048, fault="no_lab")
    assert not result["ok"] and not usb and [packet[5] for packet in t.written] == [1]
    t._dev.send_feature_report.assert_not_called()


@pytest.mark.parametrize("fault", [None, "wrong_session", "other_hid", "missing_vendor", "wrong_class", "two"])
@pytest.mark.parametrize("hub", [False, True])
def test_bulk_registry_checks_hid_ancestry_and_published_interface(monkeypatch, fault, hub):
    hid = dict(bInterfaceNumber=0, bInterfaceClass=3, IORegistryEntryChildren=[
        dict(IORegistryEntryID=12346 if fault == "other_hid" else 12345)])
    vendor = dict(bInterfaceNumber=1, bInterfaceClass=3 if fault == "wrong_class" else 255)
    screen = dict(idVendor=0x5542, idProduct=1, sessionID=0 if fault == "wrong_session" else _SESSION,
                  IORegistryEntryChildren=[hid] if fault == "missing_vendor" else [hid, vendor])
    screens = [screen, screen] if fault == "two" else [screen]
    raw = plistlib.dumps(dict(IORegistryEntryChildren=screens) if hub else screens)
    monkeypatch.setattr(mac.subprocess, "check_output", lambda *a, **kw: raw)
    if fault:
        with pytest.raises(RuntimeError):
            mac._usb_session(_PATH)
    else:
        assert mac._usb_session(_PATH) == _SESSION


def _usb(monkeypatch, fault):
    events = []
    ep = mac._Endpoint(address=0x83 if fault == "direction" else 3, attributes=3 if fault == "interrupt" else 2,
                       packet_size=512 if fault == "packet" else 64)
    alt = mac._Alt(number=1, alt=0, kind=255, count=1, endpoints=ct.pointer(ep))
    interfaces = (mac._Interface * 2)()
    interfaces[1] = mac._Interface(ct.pointer(alt), 1)
    config = mac._Config(count=2, value=0 if fault == "unconfigured" else 1, interfaces=interfaces)
    devices = (ct.c_void_p * 2)(22, 33)

    def list_devices(ctx, out):
        ct.cast(out, ct.POINTER(ct.POINTER(ct.c_void_p)))[0] = ct.cast(devices, ct.POINTER(ct.c_void_p))
        return 2

    def descriptor(dev, out):
        assert dev == 33
        out[8:14] = bytes.fromhex("42 55 01 00 01 06") if fault != "id" else bytes(6)
        return 0

    def active(dev, out):
        ct.cast(out, ct.POINTER(ct.POINTER(mac._Config)))[0] = ct.pointer(config)
        return 0

    def claim(handle, number):
        events.append(("claim", number))
        return -6 if fault == "busy" else 0

    def write(handle, address, data, size, out, timeout):
        assert address == 3 and len(data) == size and timeout == 2000
        out._obj.value = size - int(fault == "short")
        events.append(("write", size))
        return -7 if fault == "timeout" else 0

    lib = SimpleNamespace(
        libusb_init=lambda ctx: 0, libusb_exit=lambda ctx: events.append("exit"),
        libusb_get_device_list=list_devices, libusb_free_device_list=lambda d, n: events.append("free"),
        libusb_get_session_data=lambda dev: _SESSION if dev == 33 and fault != "session" else 1,
        libusb_get_device_descriptor=descriptor, libusb_get_active_config_descriptor=active,
        libusb_free_config_descriptor=lambda conf: events.append("free_config"),
        libusb_open=lambda dev, out: events.append(("open", dev)) or 0,
        libusb_close=lambda handle: events.append("close"),
        libusb_claim_interface=claim, libusb_release_interface=lambda h, n: events.append(("release", n)),
        libusb_bulk_transfer=write)
    monkeypatch.setattr(mac, "_libusb", lambda: lib)
    monkeypatch.setattr(mac, "_usb_session", Mock(side_effect=[_SESSION, _SESSION + int(fault == "changed")]))
    return events


def test_bulk_only_claims_interface_one_and_writes_whole_packets(monkeypatch):
    events = _usb(monkeypatch, None)
    with mac._bulk(_PATH) as send:
        for size in (0, 63, 65, 65537, 65600):
            with pytest.raises(ValueError):
                send(bytes(size))
        send(bytes(64))
        send(bytes(65536))
    assert events == [("open", 33), ("claim", 1), ("write", 64), ("write", 65536),
                      ("release", 1), "close", "free_config", "free", "exit"]


@pytest.mark.parametrize("fault", ["direction", "interrupt", "packet", "unconfigured", "session", "id",
                                   "changed", "busy", "short", "timeout"])
def test_bulk_failures_stop_without_retry_and_release_only_owned_resources(monkeypatch, fault):
    events = _usb(monkeypatch, fault)
    with pytest.raises((OSError, RuntimeError)), mac._bulk(_PATH) as send:
        send(bytes(64))
    assert events[-2:] == ["free", "exit"]
    assert ("close" in events) == (fault in ("changed", "busy", "short", "timeout"))
    assert (("release", 1) in events) == (fault in ("short", "timeout"))
    assert events.count(("write", 64)) == int(fault in ("short", "timeout"))
