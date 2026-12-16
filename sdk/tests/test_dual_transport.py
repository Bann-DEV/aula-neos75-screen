"""Offline dual-HID safety, concurrency and native-call tests. Never open a device."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import struct
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock
import zlib

import pytest

from neos75screen import constants as c, protocol as p, transport
from neos75screen.errors import DeviceLost, ForbiddenPacket


def _plan(head=2050, tail=53, *, cookie=17, kind=0x5A, tag=0):
    image = bytes(i % 251 for i in range(head + tail))
    start = p.build_realtime(14, struct.pack("<4sIIIIBB", b"DHD1", cookie, len(image), zlib.crc32(image),
                                             tail, kind, tag))
    features = tuple((b"DHF1" + struct.pack("<II", cookie, i) + image[off:min(head, off + 2036)]).ljust(2048, b"\0")
                     for i, off in enumerate(range(0, head, 2036)))
    sides = tuple(p.build_realtime(15, struct.pack("<IH", cookie, i) + image[off:off + 51])
                  for i, off in enumerate(range(head, len(image), 51)))
    return (start, features, sides, p.build_realtime(17, struct.pack("<I", cookie)),
            p.build_realtime(18, struct.pack("<I", cookie)))


class _Dual(transport.MockTransport):
    def __init__(self):
        super().__init__()
        self.features = []

    def supports_dual_hid(self):
        return True

    def _write_feature(self, report):
        self.features.append(report)


def _flip(data, offset):
    changed = bytearray(data)
    changed[offset] ^= 1
    return bytes(changed)


def _malformed():
    start, features, sides, commit, abort = _plan()
    for changes in (dict(cookie=0), dict(kind=0xB0), dict(kind=0xFC), dict(kind=0), dict(tag=9),
                    dict(head=0), dict(tail=0), dict(head=172800, tail=1)):
        yield _plan(**changes)
    for bad_start in (start[:-1], _flip(start, -1), _flip(start, 2),
                      p.build_realtime(14, _flip(start[6:28], 0)),
                      p.build_realtime(14, _flip(start[6:28], 12))):
        yield bad_start, features, sides, commit, abort
    for bad in (list(features), features[:1], features[::-1], features + features[:1],
                (bytearray(features[0]), features[1]), (features[0], features[1][:-1]),
                *((features[0], _flip(features[1], off)) for off in (0, 4, 8, 12, -1))):
        yield start, bad, sides, commit, abort
    for bad in (list(sides), sides[:1], sides[::-1], sides + sides[:1], (sides[0], _flip(sides[1], -1)),
                (sides[0], p.build_realtime(15, sides[1][6:14] + b"\0")),
                (sides[0], p.build_realtime(15, _flip(sides[1][6:14], -1)))):
        yield start, features, bad, commit, abort
    for end, cancel in ((abort, commit), (_flip(commit, -1), abort),
                        (commit, p.build_realtime(18, struct.pack("<I", 18)))):
        yield start, features, sides, end, cancel


def test_malformed_frames_rejected_before_first_write():
    t = _Dual()
    for plan in _malformed():
        with pytest.raises(ForbiddenPacket), t.dual_session(*plan):
            pytest.fail("invalid frame accepted")
    assert not t.written and not t.features
    with t.dual_session(*_plan()):
        pass  # a failed validation did not leave a session behind


@pytest.mark.parametrize("head,tail,kind,tag", [(1, 1, 0x5A, 0), (2036, 51, 0x5B, 8), (160000, 12800, 0x5A, 2)])
def test_complete_frame_and_no_replay(head, tail, kind, tag):
    plan = _plan(head, tail, kind=kind, tag=tag)
    start, features, sides, commit, abort = plan
    t = _Dual()
    with t.dual_session(*plan):
        t.write(start)
        for report in features:
            t.write_feature(report)
        for report in sides:
            t.write(report)
        t.write(commit)
        for report in (start, sides[0], commit, abort):
            with pytest.raises(ForbiddenPacket):
                t.write(report)
    assert t.written == [start, *sides, commit] and t.features == list(features)
    for report in (start, sides[0], commit, abort):
        with pytest.raises(ForbiddenPacket):
            t.write(report)
    with pytest.raises(ForbiddenPacket):
        t.write_feature(features[0])


def test_reject_mixed_sessions_and_wrong_order_allow_abort():
    t = _Dual()
    plan = _plan()
    start, features, sides, commit, abort = plan
    with pytest.raises(ForbiddenPacket), transport.MockTransport().dual_session(*plan):
        pytest.fail("unsupported transport")
    with t.stream_session(persistent=True), pytest.raises(ForbiddenPacket), t.dual_session(*plan):
        pytest.fail("persistent session")
    with t._guard.ep0_benchmark(1, 1, 0), pytest.raises(ForbiddenPacket), t.dual_session(*plan):
        pytest.fail("benchmark session")
    with t.dual_session(*plan):
        for nested in (t.stream_session(True), t.dual_session(*plan), t._guard.ep0_benchmark(1, 1, 0)):
            with pytest.raises(ForbiddenPacket), nested:
                pytest.fail("nested stream")
        with pytest.raises(ForbiddenPacket):
            t.write_feature(features[0])
        for packet in (abort, commit, sides[0]):
            with pytest.raises(ForbiddenPacket):
                t.write(packet)
        t.write(start)
        for packet in (start, commit, sides[1], p.build_realtime(c.RT_HELLO), _plan(cookie=18)[4]):
            with pytest.raises(ForbiddenPacket):
                t.write(packet)
        for packet in (sides[0], features[1], bytearray(features[0]), _flip(features[0], 12)):
            with pytest.raises(ForbiddenPacket):
                t.write_feature(packet)
        t.write(sides[0])
        t.write_feature(features[0])
        with pytest.raises(ForbiddenPacket):
            t.write(sides[0])
        with pytest.raises(ForbiddenPacket):
            t.write_feature(features[0])
        t.write(abort)
        with pytest.raises(ForbiddenPacket):
            t.write_feature(features[1])
    t.write(p.build_realtime(c.RT_HELLO))
    assert t.written[:3] == [start, sides[0], abort] and len(t.written) == 4


@pytest.mark.parametrize("fault", ["feature", "side", "commit"])
def test_io_failure_only_allows_abort(monkeypatch, fault):
    t = _Dual()
    plan = _plan(20, 1)
    start, features, sides, commit, abort = plan
    with t.dual_session(*plan):
        t.write(start)
        with pytest.raises(OSError), monkeypatch.context() as scoped:
            if fault == "feature":
                scoped.setattr(t, "_write_feature", Mock(side_effect=OSError("failed")))
            t.write_feature(features[0])
            if fault == "side":
                scoped.setattr(t, "_write_report", Mock(side_effect=OSError("failed")))
            t.write(sides[0])
            scoped.setattr(t, "_write_report", Mock(side_effect=OSError("failed")))
            t.write(commit)
        for packet in (sides[0], commit):
            with pytest.raises(ForbiddenPacket):
                t.write(packet)
        t.write(abort)
    assert t.written[-1] == abort


def test_feature_and_ep2_overlap_but_commit_waits_for_device(monkeypatch):
    t = _Dual()
    plan = _plan(20, 1)
    start, features, sides, commit, _ = plan
    writing, release = threading.Event(), threading.Event()

    def send(report):
        writing.set()
        assert release.wait(3)

    monkeypatch.setattr(t, "_write_feature", send)
    with t.dual_session(*plan), ThreadPoolExecutor(2) as pool:
        t.write(start)
        pending = pool.submit(t.write_feature, features[0])
        try:
            assert writing.wait(1)
            pool.submit(t.write, sides[0]).result(1)
            committing = pool.submit(t.write, commit)
            assert not committing.done() and t.written == [start, sides[0]]
        finally:
            release.set()
        pending.result(1)
        committing.result(1)
    assert t.written == [start, sides[0], commit]


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(transport.ReaderThread, "start", lambda _: None)
    monkeypatch.setattr(transport.ReaderThread, "stop", lambda _: None)
    dev = Mock()
    dev.write.return_value = 65
    dev.send_feature_report.return_value = 2049
    dev.get_report_descriptor.return_value = bytes.fromhex(
        "06 60 ff 09 61 a1 01 09 62 15 00 26 ff 00 95 40 75 08 81 02 09 03 75 08 91 02 09 04 96 00 08 b1 02 c0")
    with transport.HidapiTransport(SimpleNamespace(device=lambda: dev), b"fake") as hid:
        yield hid, dev


def test_mac_caps_and_zero_id(mac):
    t, dev = mac
    assert t.supports_dual_hid()
    plan = _plan(20, 1)
    with t.dual_session(*plan):
        t.write(plan[0])
        t.write_feature(plan[1][0])
        t.write(plan[2][0])
        t.write(plan[3])
    dev.send_feature_report.assert_called_once_with(b"\0" + plan[1][0])
    assert dev.write.call_count == 3
    dev.get_report_descriptor.return_value = dev.get_report_descriptor.return_value[:-4] + b"\x04\xb1\x02\xc0"
    assert not t.supports_dual_hid()
    dev.get_report_descriptor.side_effect = OSError("unavailable")
    assert not t.supports_dual_hid()
    t.close()
    dev.close.assert_called_once()


def test_mac_concurrent_side_while_feature_pending_then_short_write(mac):
    t, dev = mac
    entered, release = threading.Event(), threading.Event()

    def short(packet):
        entered.set()
        assert release.wait(3)
        return len(packet) - 1

    dev.send_feature_report.side_effect = short
    plan = _plan(100, 1)
    with t.dual_session(*plan), ThreadPoolExecutor(2) as pool:
        t.write(plan[0])
        pending = pool.submit(t.write_feature, plan[1][0])
        try:
            assert entered.wait(1)
            pool.submit(t.write, plan[2][0]).result(1)
        finally:
            release.set()
        with pytest.raises(OSError, match="2048/2049"):
            pending.result(1)
        with pytest.raises(ForbiddenPacket):
            t.write(plan[3])
        t.write(plan[4])
    assert dev.write.call_count == 3


def test_mac_timeout_invalidates_handle_and_defers_close(mac, monkeypatch):
    t, dev = mac
    release, closed = threading.Event(), threading.Event()
    dev.send_feature_report.side_effect = lambda _: release.wait(3)
    dev.close.side_effect = closed.set
    monkeypatch.setattr(transport, "_FEATURE_TIMEOUT_S", 0.1)
    plan = _plan()
    try:
        with t.dual_session(*plan):
            t.write(plan[0])
            with pytest.raises(TimeoutError):
                t.write_feature(plan[1][0])
            with pytest.raises(DeviceLost):
                t.write(plan[2][0])
        t.close()
        assert not closed.is_set() and not t.supports_dual_hid()
    finally:
        release.set()
    assert closed.wait(1)


@pytest.mark.parametrize("wide", [True, False])
def test_windows_selects_native_only_for_confirmed_dual_descriptor(monkeypatch, wide):
    path = r"\\?\hid#vid_5542&pid_0001#1"
    entry = transport.ScreenInterface(path.encode(), None, c.USAGE_PAGE, c.USAGE, 0)
    hid = object()
    native, ordinary = Mock(), Mock()
    win = SimpleNamespace(path_supports_dual_hid=Mock(return_value=wide), WindowsTransport=native)
    monkeypatch.setitem(sys.modules, "neos75screen._win32", win)
    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(transport, "_hidapi", lambda: hid)
    monkeypatch.setattr(transport, "_enumerate_screens", lambda _: [entry])
    monkeypatch.setattr(transport, "HidapiTransport", ordinary)
    monkeypatch.setattr("neos75screen.service.paths.remaining_reboot_silence", lambda: 0)
    assert transport.open_transport() is (native if wide else ordinary).return_value
    win.path_supports_dual_hid.assert_called_once_with(path)
    (ordinary if wide else native).assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 overlapped ctypes structures")
def test_windows_caps_require_exact_collection_and_report_lengths(monkeypatch):
    from neos75screen import _win32 as w

    caps = w._HidpCaps(0x61, 0xFF60, 65, 65, 2049)
    monkeypatch.setattr(w, "_path_caps", lambda _: caps)
    assert w.path_supports_dual_hid("mock")
    for field, value in (("UsagePage", 1), ("Usage", 1), ("InputReportByteLength", 64),
                         ("OutputReportByteLength", 66), ("FeatureReportByteLength", 2048),
                         ("FeatureReportByteLength", 1025)):
        with monkeypatch.context() as scoped:
            scoped.setattr(caps, field, value)
            assert not w.path_supports_dual_hid("mock")
    monkeypatch.setattr(w, "_path_caps", Mock(side_effect=OSError("invalid")))
    assert not w.path_supports_dual_hid("mock")


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 overlapped ctypes structures")
@pytest.mark.parametrize(("written", "message"), [(None, "timed out"), (0, "0/65 bytes"), (64, "64/65 bytes")])
def test_windows_output_distinguishes_short_write_and_timeout(monkeypatch, written, message):
    from neos75screen import _win32 as w

    monkeypatch.setattr(w, "_k32", Mock())
    monkeypatch.setattr(w, "_finish_io", Mock(return_value=written))
    t = w.WindowsTransport.__new__(w.WindowsTransport)
    t._handle, t._write_event = 11, 33
    with pytest.raises(OSError, match=message):
        t._write_report(_plan()[0])


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 overlapped ctypes structures")
def test_windows_feature_uses_own_event_and_cancels_only_its_overlapped(monkeypatch):
    from neos75screen import _win32 as w

    k32, hid = Mock(), Mock()
    monkeypatch.setattr(w, "_k32", k32)
    monkeypatch.setattr(w, "_hid", hid)
    k32.CreateEventW.return_value = 44
    k32.WaitForSingleObject.return_value = 0
    k32.GetOverlappedResult.return_value = True

    def caps(data, pointer):
        obj = pointer._obj
        obj.UsagePage, obj.Usage = c.USAGE_PAGE, c.USAGE
        obj.InputReportByteLength = obj.OutputReportByteLength = 65
        obj.FeatureReportByteLength = 2049
        return w._HIDP_STATUS_SUCCESS

    hid.HidP_GetCaps.side_effect = caps
    t = w.WindowsTransport.__new__(w.WindowsTransport)
    transport.Transport.__init__(t)
    t._handle, t._read_event, t._write_event, t._feature_event = 11, 22, 33, None
    plan = _plan()
    with t.dual_session(*plan):
        monkeypatch.setattr(t, "_write_report", Mock())
        t.write(plan[0])
        t.write_feature(plan[1][0])
        call = k32.DeviceIoControl.call_args.args
        assert call[:4] == (11, 0xB0191, b"\0" + plan[1][0], 2049) and call[-1]._obj.hEvent == 44
        k32.WaitForSingleObject.return_value = 258
        k32.GetOverlappedResult.return_value = False
        monkeypatch.setattr(w.ctypes, "get_last_error", lambda: 995)
        with pytest.raises(TimeoutError):
            t.write_feature(plan[1][1])
        assert k32.CancelIoEx.call_args.args[1]._obj is k32.DeviceIoControl.call_args.args[-1]._obj
        t.write(plan[4])
    hid.HidD_FreePreparsedData.assert_called_once()
    hid.HidP_GetCaps.side_effect = OSError("bad descriptor")
    assert not t.supports_dual_hid()
    t.close()
    assert [item.args[0] for item in k32.CloseHandle.call_args_list] == [44, 22, 33, 11]
