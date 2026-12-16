"""Offline EP0 benchmark checks. No Windows, service or hardware required."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from pathlib import Path
import struct
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
import zlib

import pytest

from fake_device import FakeScreen, a5
from neos75screen import ForbiddenPacket, MockTransport
from neos75screen.guard import PacketGuard

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hwtest import bench_ep0 as bench


def _ctrl(op, cookie=17, limit=1, crc=42):
    body = struct.pack("<BII", op, cookie, limit)
    return a5(0x3B, b"\x0aE0B1" + body + (b"" if op else struct.pack("<I", crc))).ljust(64, b"\0")


def _data(cookie=17, seq=0, sub=11):
    return a5(0x3B, bytes([sub]) + b"E0B1" + struct.pack("<II", cookie, seq) + bytes(range(45)))


def test_ep0_guard_session_is_explicit_and_endpoint_specific():
    guard = PacketGuard()
    start, data, stop = _ctrl(1), _data(), _ctrl(0)
    for report in (start, data, stop):
        for ep0 in (True, False):
            with pytest.raises(ForbiddenPacket):
                guard.check(report, ep0=ep0)
    with guard.ep0_benchmark(17, 1, 42):
        with pytest.raises(ForbiddenPacket):
            guard.open_stream(False)
        with pytest.raises(ForbiddenPacket):
            guard.check(data, ep0=True)
        for invalid in (stop, _ctrl(2), _ctrl(1, cookie=18), _ctrl(1, limit=2), start[:-1] + b"x"):
            with pytest.raises(ForbiddenPacket):
                guard.check(invalid)
        guard.check(start)
        for invalid in (data, start, _ctrl(0, crc=0), _ctrl(0, cookie=18), _ctrl(0, limit=2)):
            with pytest.raises(ForbiddenPacket):
                guard.check(invalid)
        for invalid in (start, stop, _data(18), _data(seq=1), data[:-1], data[:-1] + bytes([data[-1] ^ 1])):
            with pytest.raises(ForbiddenPacket):
                guard.check(invalid, ep0=True)
        guard.check(data, ep0=True)
        for invalid in (data, _data(seq=1)):
            with pytest.raises(ForbiddenPacket):
                guard.check(invalid, ep0=True)
        guard.check(stop)
        with pytest.raises(ForbiddenPacket):
            guard.check(start)
    with pytest.raises(ForbiddenPacket):
        guard.check(start)


@pytest.mark.parametrize("cookie,limit,crc", [(0, 1, 0), (1 << 32, 1, 0), (1, 0, 0), (1, 60001, 0), (1, 1, -1)])
def test_guard_rejects_out_of_range_sessions(cookie, limit, crc):
    with pytest.raises(ForbiddenPacket), PacketGuard().ep0_benchmark(cookie, limit, crc):
        pytest.fail("unexpected benchmark")


@pytest.mark.parametrize("mode,count", [(0, 1), (True, 1), (7, 1), (3, 15), (3, 17), (6, 31), (6, 33)])
def test_lab_guard_rejects_unknown_mode_and_partial_feature(mode, count):
    with pytest.raises(ForbiddenPacket), PacketGuard().ep0_benchmark(17, count, 42, mode=mode):
        pytest.fail("unexpected benchmark")


@pytest.mark.parametrize("mode", [1, 2, 3, 4, 5, 6])
def test_lab_guard_separates_interrupt_and_control_sequences(mode):
    guard = PacketGuard()
    side, ep0 = _data(sub=12), _data()
    count = 16 if mode in (3, 6) else 1
    with pytest.raises(ForbiddenPacket):
        guard.check(side)
    with guard.ep0_benchmark(17, count, 42, mode=mode):
        with pytest.raises(ForbiddenPacket):
            guard.check(side)
        guard.check(_ctrl(mode, limit=count))
        with pytest.raises(ForbiddenPacket):
            guard.check(side, ep0=True)
        for invalid in (ep0, _data(cookie=18, sub=12), _data(seq=1, sub=12)):
            with pytest.raises(ForbiddenPacket):
                guard.check(invalid)
        if mode in (4, 5):
            guard.check(side)
            with pytest.raises(ForbiddenPacket):
                guard.check(_data(seq=1, sub=12))
        with pytest.raises(ForbiddenPacket):
            guard.check(side)
        if mode == 5:
            with pytest.raises(ForbiddenPacket):
                guard.check(ep0, ep0=True)
        else:
            guard.check(ep0, ep0=True)
        guard.check(_ctrl(0, limit=count))


@pytest.mark.parametrize("mode", [4, 5])
def test_side_guard_requires_exact_hello_after_48_packets(mode):
    guard = PacketGuard()
    hello = a5(0x3B, b"\x01").ljust(64, b"\0")
    with guard.ep0_benchmark(17, 49, 42, mode=mode):
        guard.check(_ctrl(mode, limit=49))
        with pytest.raises(ForbiddenPacket):
            guard.check(hello)
        for seq in range(48):
            guard.check(_data(seq=seq, sub=12))
        for invalid in (_data(seq=48, sub=12), hello[:-1] + b"x"):
            with pytest.raises(ForbiddenPacket):
                guard.check(invalid)
        guard.check(hello)
        with pytest.raises(ForbiddenPacket):
            guard.check(hello)
        guard.check(_data(seq=48, sub=12))
        guard.check(_ctrl(0, limit=49))


class _Device:
    def __init__(self, fault=None, *, lab=False):
        self.fake = FakeScreen(profile="v5")
        self.fake.flags2 |= 0xC0 if lab else 0x40
        self.fault = fault
        self.calls = []
        self.packets = []
        self.side = []
        self.side_ready = threading.Event()
        self.sizes = []

    def interrupt(self, report):
        if report[5] == 1:
            return self.fake(report)
        if report[5] == 12:
            assert self.mode in (4, 5)
            self._receive(report, 12, self.side)
            self.side_ready.set()
            return []
        assert report[5:10] == b"\x0aE0B1"
        op, cookie, count = struct.unpack_from("<BII", report, 10)
        assert cookie and 1 <= count <= 60000
        self.calls.append((op, cookie, count))
        if op:
            assert report[3] == 15 and 1 <= op <= 8
            self.mode = op
            self.packets, self.side = [], []
            self.side_ready.clear()
        else:
            assert self.calls[-2] == (self.mode, cookie, count)
            assert report[3] == 19
        crc = zlib.crc32(b"".join(self.packets))
        if not op and len(self.packets) == count:
            assert struct.unpack_from("<I", report, 19)[0] == crc
        if self.fault == "timeout" and op:
            return []
        if self.fault == "cookie" and op:
            cookie ^= 1
        seen = len(self.packets) - int(not op and self.fault == "seen")
        stats = struct.pack("<BB4s7I", int(self.fault == "rc" and op), op, b"E0B1", cookie, count,
                            seen, int(self.fault == "bad"), crc ^ int(self.fault == "crc"), 0xFFFFFFFE, 1)
        if self.mode in (4, 5) and self.fault != "missing_side":
            stats += struct.pack("<3I", len(self.side) + int(self.fault == "side_count"),
                                 int(self.fault == "side_bad"),
                                 zlib.crc32(b"".join(self.side)) ^ int(self.fault == "side_crc"))
        return [a5(0x3B, b"\x21\x01"), a5(0x3B, b"\x0a" + stats)]

    def control(self, report):
        assert self.mode != 5 and len(report) == (1024 if self.mode in (3, 6) else 64)
        if self.mode == 4:
            assert self.side_ready.wait(1)
        self.sizes.append(len(report))
        for off in range(0, len(report), 64):
            self._receive(report[off:off + 64], 11, self.packets)

    def _receive(self, report, sub, lane):
        op, cookie, limit = self.calls[-1]
        assert op == self.mode and len(lane) < limit
        assert report[:10] == bytes.fromhex("a5 3b 00 3b 00") + bytes([sub]) + b"E0B1"
        assert len(report) == 64 and sum(report[1:]) & 255 == 255
        assert struct.unpack_from("<II", report, 10) == (cookie, len(lane))
        if self.fault == "write":
            raise OSError("test failure")
        lane.append(report)


def test_ep0_single_probe_precedes_timed_batches():
    device = _Device()
    transport = MockTransport(device.interrupt)
    result = bench.run_benchmark(transport, device.control, (64, 127))
    assert result["ok"] and result["prebuilt"]
    assert [p[5] for p in transport.written] == [1] + [10] * 6
    assert [r["count"] for r in result["rounds"]] == [1, 64, 127]
    for row in result["rounds"]:
        assert row["count"] == row["seen"] == row["sent"]
        assert row["crc32"] == row["expected_crc32"] and row["bad"] == 0
        assert row["device_span_ms"] == 3
        assert row["report_Bps"] == 64 * row["reports_per_s"]
        assert row["payload_Bps"] == 45 * row["reports_per_s"]
        assert row["latency_us"]["p95"] <= row["latency_us"]["p100"]


@pytest.mark.parametrize("mode,op", [("early", 2), ("feature", 3), ("dual", 4), ("ep2", 5), ("feature-late", 6)])
@pytest.mark.parametrize("sender", ["python", "precheck"])
def test_lab_modes_check_each_block_and_report_each_lane(monkeypatch, mode, op, sender):
    device = _Device(lab=True)
    t = MockTransport(device.interrupt)
    checked = []
    check = t._guard.check

    def record(report, *, ep0=False):
        check(report, ep0=ep0)
        if ep0:
            checked.append(report)

    def send(report):
        _, _, limit = device.calls[-1]
        if sender == "precheck":
            assert len(checked) + len(device.packets) == limit
        assert report == b"".join(checked[:len(report) // 64])
        device.control(report)
        del checked[:len(report) // 64]

    monkeypatch.setattr(t._guard, "check", record)
    result = bench.run_benchmark(t, send, (1, 32), options=bench.Options(mode, sender))
    assert result["ok"] and not checked
    assert [action for action, _, _ in device.calls] == [op, 0, op, 0]
    blocks = 16 if op in (3, 6) else 1
    assert [r["count"] for r in result["rounds"]] == [blocks, 32]
    assert device.sizes == ([] if op == 5 else [64 * blocks] * (1 + 32 // blocks))
    for r in result["rounds"]:
        assert r["blocks_per_call"] == blocks
        assert r["seen"] == r["sent"] == (0 if op == 5 else r["count"])
        assert r["crc32"] == r["expected_crc32"] and r["bad"] == 0
        assert r["report_Bps"] == pytest.approx(r["ep0_Bps"] + r["ep2_Bps"])
        if op in (4, 5):
            assert 0 < r["side_sent"] == r["side_seen"] <= r["count"]
            assert r["side_bad"] == 0 and r["side_crc32"] == r["expected_side_crc32"]
            assert r["ep2_Bps"] == pytest.approx(r["side_seen"] * 64 / r["elapsed_s"])
            if op == 5:
                assert r["side_sent"] == r["count"] and not r["ep0_Bps"] and not r["latency_us"]
        else:
            assert "side_seen" not in r and r["ep2_Bps"] == 0


@pytest.mark.parametrize("mode", ["early", "feature", "dual", "ep2", "feature-late"])
def test_standard_benchmark_firmware_never_receives_lab_requests(mode):
    device = _Device()
    t = MockTransport(device.interrupt)
    result = bench.run_benchmark(t, device.control, (1, 32), options=bench.Options(mode))
    assert not result["ok"] and not result["rounds"] and not device.calls
    assert [r[5] for r in t.written] == [1]


@pytest.mark.parametrize("count", [48, 96, 97])
def test_ep2_confirms_each_48_packets_only_if_more_remain(count):
    device = _Device(lab=True)
    t = MockTransport(device.interrupt)
    result = bench.run_benchmark(t, pytest.fail, (1, count), options=bench.Options("ep2"))
    assert result["ok"] and result["rounds"][-1]["side_seen"] == count
    full, tail = divmod(count - 1, 48)
    expected = [1, 10, 12, 10, 10] + ([12] * 48 + [1]) * full + [12] * (tail + 1) + [10]
    assert [r[5] for r in t.written] == expected


def test_ep2_stops_immediately_if_intermediate_hello_loses_lab_flag():
    device = _Device(lab=True)

    def interrupt(report):
        if report[5] == 1 and device.side:
            device.fake.flags2 &= ~0x80
        return device.interrupt(report)

    t = MockTransport(interrupt)
    result = bench.run_benchmark(t, pytest.fail, (1, 97), options=bench.Options("ep2"))
    assert not result["ok"] and "EP2" in result["error"]
    assert len(device.side) == 48 and device.calls[-1][0] == 0


@pytest.mark.parametrize("mode,fault", [
    ("dual", "crc"), ("dual", "side_crc"), ("dual", "side_count"), ("dual", "side_bad"),
    ("dual", "missing_side"), ("ep2", "side_crc"), ("ep2", "write"), ("early", "write"),
    ("feature", "bad"), ("feature-late", "seen"),
])
def test_lab_fault_on_either_lane_aborts_before_next_round(mode, fault):
    device = _Device(fault, lab=True)
    result = bench.run_benchmark(MockTransport(device.interrupt), device.control, (1, 32), options=bench.Options(mode))
    assert not result["ok"] and result["error"] and len(result["rounds"]) == 1
    assert len(device.calls) == 2 and device.calls[-1][0] == 0
    row = result["rounds"][0]
    assert not row["ok"] and "report_Bps" not in row
    if fault.startswith("side_"):
        assert row["crc32"] == row["expected_crc32"] and "EP2" in result["error"]
    if fault == "crc":
        assert row["side_crc32"] == row["expected_side_crc32"]


@pytest.mark.parametrize("options,count", [
    (bench.Options("feature"), 15), (bench.Options("feature-late"), 17),
    (bench.Options("feature", "ioctl", 16), 16), (bench.Options("ep2", "hidd"), 64),
    (bench.Options("other"), 64), (bench.Options(sender="other"), 64),
    (bench.Options(depth=2), 64), (bench.Options(sender="ioctl", depth=3), 64),
])
def test_invalid_options_fail_before_hello(options, count):
    t = MockTransport()
    with pytest.raises(ValueError):
        native = Mock() if options.sender in ("ioctl", "hidd") else None
        bench.run_benchmark(t, pytest.fail, (1, count), options=options, native=native)
    assert not t.written


@pytest.mark.parametrize("sender,native", [("hidd", None), ("ioctl", None), ("python", object()), ("precheck", object())])
def test_native_sender_mismatch_fails_before_hello(sender, native):
    t = MockTransport()
    with pytest.raises(ValueError):
        bench.run_benchmark(t, pytest.fail, (1,), options=bench.Options(sender=sender), native=native)
    assert not t.written


@pytest.mark.parametrize("mode", ["feature", "feature-late"])
@pytest.mark.parametrize("sender,depth", [("hidd", 1), ("ioctl", 4)])
def test_native_feature_counts_blocks_with_one_latency_per_hid_report(mode, sender, depth):
    device = _Device(lab=True)

    def batch(reports):
        assert len(reports) % 16 == 0
        for i in range(0, len(reports), 16):
            device.control(b"".join(reports[i:i + 16]))
        samples = [1000] * (len(reports) // 16)
        return sum(samples), samples

    result = bench.run_benchmark(MockTransport(device.interrupt), pytest.fail, (1, 32),
                                 options=bench.Options(mode, sender, depth), native=SimpleNamespace(send=batch))
    assert result["ok"] and device.sizes == [1024] * 3
    assert [r["sent"] for r in result["rounds"]] == [16, 32]
    assert all(r["latency_us"]["p50"] == 1 for r in result["rounds"])


@pytest.mark.parametrize("sender,depth", [("hidd", 1), ("ioctl", 1), ("ioctl", 2), ("ioctl", 4), ("ioctl", 8)])
def test_native_prechecks_full_round_then_chunks_at_2048(monkeypatch, sender, depth):
    device = _Device()
    t = MockTransport(device.interrupt)
    checked, batches = [], []
    check = t._guard.check

    def record(report, *, ep0=False):
        check(report, ep0=ep0)
        if ep0:
            checked.append(report)

    def batch(reports):
        batches.append(len(reports))
        assert len(checked) == device.calls[-1][2]
        offset = len(device.packets)
        assert reports == checked[offset:offset + len(reports)]
        for r in reports:
            device.control(r)
        if len(device.packets) == len(checked):
            checked.clear()
        return 2500 * len(reports), [2500] * len(reports)

    monkeypatch.setattr(t._guard, "check", record)
    tick = Mock()
    result = bench.run_benchmark(t, pytest.fail, (1, 2050), options=bench.Options("output", sender, depth),
                                 native=SimpleNamespace(send=batch), heartbeat=tick)
    assert result["ok"] and batches == [1, 2048, 2] and not checked
    assert tick.call_count == 3 and result["rounds"][-1]["latency_us"]["p50"] == 2.5


def test_native_failure_never_retries_with_python():
    device = _Device()
    native = Mock()
    native.send.side_effect = OSError("native error")
    result = bench.run_benchmark(MockTransport(device.interrupt), pytest.fail, (1, 64),
                                 options=bench.Options(sender="hidd"), native=native)
    assert not result["ok"] and result["error"] == "native error"
    assert [op for op, _, _ in device.calls] == [1, 0]
    native.send.assert_called_once()


@pytest.mark.parametrize("profile,proto,flags", [("v2-knob", 2, 0x40), ("v5", 2, 0x3F), ("v5", 3, 0x7F)])
def test_ep0_only_after_compatible_hello(profile, proto, flags):
    fake = FakeScreen(profile=profile, proto_version=proto)
    fake.flags2 = flags
    t = MockTransport(fake)
    t.inject(_Device().fake(a5(0x3B, b"\x01").ljust(64, b"\0"))[0])  # stale valid experimental HELLO
    result = bench.run_benchmark(t, lambda _: pytest.fail("unexpected EP0"))
    assert not result["ok"] and result["rounds"] == []
    assert [p[5] for p in t.written] == [1]


@pytest.mark.parametrize("fault", ["timeout", "rc", "cookie", "seen", "bad", "crc", "write"])
def test_ep0_failure_stops_probe_and_restores_guard(fault):
    device = _Device(fault)
    t = MockTransport(device.interrupt)
    result = bench.run_benchmark(t, device.control, (1, 64), timeout_s=0.02)
    assert not result["ok"] and result["error"] and len(result["rounds"]) == 1
    assert [op for op, _, _ in device.calls] == [1, 0]
    assert "report_Bps" not in result["rounds"][0]
    if fault in ("timeout", "rc", "cookie", "write"):
        assert result["rounds"][0]["sent"] == 0
    with pytest.raises(ForbiddenPacket):
        t.write(_ctrl(1))
    t.write(a5(0x3B, b"\x01"))


@pytest.mark.parametrize("busy", [True, False])
def test_ep0_ownership_and_recovery(monkeypatch, busy):
    log = []

    @contextmanager
    def mutex():
        log.append("lock")
        try:
            yield
        finally:
            log.append("unlock")

    def worker(counts, options):
        log.append("worker")
        raise TimeoutError("test timeout")

    status = {"runner": {"state": "stopped"}, "device": {"state": "connected" if busy else "idle"}}
    ops = SimpleNamespace(FlashMutex=mutex, require_hid_ready=lambda: log.append("ready"),
                          aula_hub_running=lambda: False, device_directories=lambda: [0, 1],
                          running_service_status=lambda i: status if i else None)
    patch = SimpleNamespace(pause_service=lambda: (log.append("pause"), "running", "old-session"),
                            resume_service=lambda _, resume: log.append("resume") if resume else None)
    monkeypatch.setitem(sys.modules, "dfu_ops", ops)
    monkeypatch.setitem(sys.modules, "patch_screen", patch)
    monkeypatch.setattr(bench, "_isolated", worker)
    with pytest.raises(RuntimeError if busy else TimeoutError):
        bench._exclusive((1,))
    assert log == ["lock", "ready", "pause", *([] if busy else ["worker"]), "unlock", "resume"]


def test_worker_uses_one_exclusive_handle_and_zero_report_id(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    device = _Device()
    t = MockTransport(device.interrupt)
    t._handle = 123
    win = SimpleNamespace(enumerate_screens=lambda: [SimpleNamespace(path="fake")], WindowsTransport=Mock(return_value=t))
    monkeypatch.setitem(sys.modules, "neos75screen._win32", win)

    def write(handle, packet, size):
        assert handle == 123 and len(packet) == size == 65 and packet[0] == 0
        device.control(packet[1:])
        return True

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(HidD_SetOutputReport=write), raising=False)
    pipe = Mock()
    bench._worker((1,), pipe)
    assert pipe.send.call_args.args[0]["ok"] and t._closed
    win.WindowsTransport.assert_called_once_with("fake", exclusive=True)


@pytest.mark.parametrize("length", [0, 1024, 1025, 1026])
def test_worker_checks_feature_descriptor_before_any_write(monkeypatch, length):
    monkeypatch.setattr(sys, "platform", "win32")
    device = _Device(lab=True)
    t = MockTransport(device.interrupt)
    t._handle = 123

    class Caps(ctypes.Structure):
        _fields_ = [("FeatureReportByteLength", ctypes.c_ushort)]

    def get_caps(data, dest):
        dest._obj.FeatureReportByteLength = length
        return 1

    def write(handle, packet, size):
        assert handle == 123 and len(packet) == size == 1025 and packet[0] == 0
        device.control(packet[1:])
        return True

    hid = SimpleNamespace(HidD_GetPreparsedData=Mock(return_value=True), HidP_GetCaps=get_caps,
                          HidD_FreePreparsedData=Mock())
    win = SimpleNamespace(_hid=hid, _HidpCaps=Caps, _HIDP_STATUS_SUCCESS=1,
                          enumerate_screens=lambda: [SimpleNamespace(path="fake")], WindowsTransport=Mock(return_value=t))
    monkeypatch.setitem(sys.modules, "neos75screen._win32", win)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(HidD_SetFeature=write), raising=False)
    pipe = Mock()
    bench._worker((1,), pipe, bench.Options("feature"))
    assert pipe.send.call_args.args[0]["ok"] == (length == 1025) and t._closed
    hid.HidD_FreePreparsedData.assert_called_once()
    assert device.sizes == ([1024] if length == 1025 else [])
    if length != 1025:
        assert not t.written


def test_native_timeout_kills_stalled_worker(monkeypatch):
    ctx, rx, tx = MagicMock(), MagicMock(), MagicMock()
    ctx.Pipe.return_value = rx, tx
    rx.poll.return_value = False
    worker = ctx.Process.return_value
    worker.is_alive.side_effect = [True, False]
    monkeypatch.setattr(bench.multiprocessing, "get_context", lambda _: ctx)
    with pytest.raises(TimeoutError):
        bench._isolated((1,))
    worker.kill.assert_called_once()
    rx.poll.assert_called_once_with(8)


def test_bulk_requires_dedicated_channel_and_explicit_session():
    guard = PacketGuard()
    data = _data(sub=13)
    with pytest.raises(ForbiddenPacket):
        guard.check(data, bulk=True)
    with guard.ep0_benchmark(17, 1, 42, mode=8, wide=True, bulk=True):
        guard.check(_ctrl(8))
        for kwargs in ({}, {"ep0": True}, {"ep0": True, "bulk": True}):
            with pytest.raises(ForbiddenPacket):
                guard.check(data, **kwargs)
        for bad in (_data(), _data(sub=12), _data(sub=13, seq=1), data[:-1] + bytes([data[-1] ^ 1])):
            with pytest.raises(ForbiddenPacket):
                guard.check(bad, bulk=True)
        guard.check(data, bulk=True)
        with pytest.raises(ForbiddenPacket):
            guard.check(data, bulk=True)
        guard.check(_ctrl(0))


@pytest.mark.parametrize("sender", ["python", "precheck"])
@pytest.mark.parametrize("fault", [None, "write", "crc", "bad", "seen", "missing_flag"])
def test_bulk_counts_partial_batch_and_does_not_fallback(sender, fault):
    device = _Device(fault, lab=True)
    device.fake.flags2 |= 0x100 if fault == "missing_flag" else 0x300
    sizes = []
    def send(batch):
        sizes.append(len(batch))
        for i in range(0, len(batch), 64):
            device._receive(batch[i:i + 64], 13, device.packets)
    result = bench.run_benchmark(MockTransport(device.interrupt), pytest.fail, [1, 1031],
                                 options=bench.Options("bulk", sender), bulk_send=send)
    if fault:
        assert not result["ok"] and result["error"]
        assert sizes == ([] if fault == "missing_flag" else [64])
    else:
        assert result["ok"] and sizes == [64, 65536, 448]
        row = result["rounds"][-1]
        assert row["sent"] == row["seen"] == 1031
        assert row["calls"] == 2 and row["bulk_Bps"] == row["report_Bps"]
        assert row["ep0_Bps"] == row["ep2_Bps"] == 0
