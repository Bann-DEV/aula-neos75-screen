"""Per-connection frame diagnostics through the real SDK and in-memory HID transport."""
from concurrent.futures import ThreadPoolExecutor
import json
import struct
from threading import Event

import pytest

from conftest import gradient
from neos75screen import Timeouts, constants as c, protocol as p
from neos75screen.errors import FrameRejected
from neos75screen.imaging import encode_jpeg


def _frame(screen):
    return screen.show_rgb565(bytes(32 * 32 * 2), width=32, height=32)


@pytest.mark.parametrize("profile,version", [("v3l", 3), ("v4", 4)])
def test_legacy_ba_confirms_only_visible_frames(connect, monkeypatch, profile, version):
    # v1.8.1 / v1.10.1 runtime.c: 23-byte HELLO and untagged 6-byte FRAME_DONE.
    screen, fake, wire = connect(profile=profile, keepalive=False)
    monkeypatch.setattr(wire, "supports_dual_hid", lambda: True)
    monkeypatch.setattr(wire, "_write_feature", lambda _: pytest.fail("unexpected Feature transfer"))
    caps = screen.hello()
    assert (caps.proto_version, caps.patch_version, caps.flags, caps.flags2) == (2, version, 127, 0)
    assert (caps.buffers, caps.host_timeout_ms, caps.max_region_pixels) == (1, 10000, 40960)
    assert not caps.ext_caps and not screen.dual_hid_active
    screen.ack_window = 2
    assert screen.set_pages(3) == 0
    screen.frame_page = 0
    jpeg = encode_jpeg(gradient((480, 360)))
    assert 4096 < len(jpeg) <= screen.cache_slot_bytes == 30292
    fake.seq = 0xFFFE
    cached = screen.cache_page(1, jpeg)
    assert cached.shown and cached.seq == 0xFFFF and fake.cache_slots[1] == jpeg and not fake.shown
    trace = screen.display_trace()
    assert trace["cache_confirmed"] == 1 and trace["confirmed"] == 0 and trace["first_ms"] is None

    shown = screen.show_jpeg(jpeg)
    assert shown.shown and shown.seq == 0 and len(fake.shown) == 1
    first = screen.display_trace()
    assert first["confirmed"] == 1 and first["first_ms"] >= 0
    assert screen.show_region(encode_jpeg(gradient((320, 128))), 16, 16).shown
    starts = [r for r in wire.written if r[:4] == b"\xba\x06\xaa\x5a"]
    assert [r[8] for r in starts] == [0, 1, 1]  # cache untagged, both foreground frames target page 0
    trace = screen.display_trace()
    assert trace["channel"] == "ba" and trace["stage"] == "FRAME_DONE"
    assert trace["confirmed"] == 2 and trace["cache_confirmed"] == 1 and trace["dual_confirmed"] == 0
    assert trace["first_ms"] == first["first_ms"] and trace["first_error"] is None


@pytest.mark.parametrize("profile", ["v3l", "v4"])
def test_legacy_status_cannot_replace_frame_done(connect, profile):
    screen, _, _ = connect(profile=profile, send_events=False, keepalive=False)
    screen._timeouts = Timeouts(frame_done=0.02)
    result = screen.show_jpeg(encode_jpeg(gradient((480, 360))))
    assert result.timed_out and result.device_status.frames_ok == 1
    trace = screen.display_trace()
    assert trace["confirmed"] == trace["dual_confirmed"] == 0 and trace["first_ms"] is None
    assert trace["channel"] == "ba" and trace["first_error"]["kind"] == "Timeout"


def _dual(connect, monkeypatch, *, feature=None, control=None):
    screen, _, wire = connect(profile="v6", keepalive=False)
    output = wire._write_report

    def write(report):
        sub = report[5] if report[:2] == b"\xA5\x3B" else None
        if control:
            control(sub)
        if sub == c.RT_DUAL_START:
            wire.written.append(report)
            wire.inject(p.build_realtime(sub, b"\0" + report[10:14]))
        elif sub == c.RT_DUAL_COMMIT:
            done = struct.pack("<BHH", c.FRAME_SHOWN, 7, 3) + report[6:10]
            wire.inject(p.build_realtime(c.RT_EVENT_FRAME_DONE, done))
        elif sub == c.RT_DUAL_ABORT:
            wire.inject(p.build_realtime(sub, b"\0" + report[6:10]))
        elif sub != c.RT_DUAL_SIDE:
            output(report)

    monkeypatch.setattr(wire, "supports_dual_hid", lambda: True)
    monkeypatch.setattr(wire, "_write_report", write)
    monkeypatch.setattr(wire, "_write_feature", feature or (lambda report: None))
    screen.hello()
    assert screen.dual_hid_active
    return screen, wire


@pytest.mark.parametrize("platform,build", [
    ("darwin", "V1.0.3 Nov 11 2026 00:21:02"),
    ("darwin", "V1.0.3 Sep  6 2026 23:18:16"),
    ("win32", "V1.0.3 Sep  6 2026 20:47:09"),
    ("win32", "V1.0.3 Sep 6 2026 20:47:09"),
    ("win32", None),
])
def test_v6_serializes_high_speed_reports_from_first_cache_fill(connect, monkeypatch, platform, build):
    import fake_device
    import threading

    monkeypatch.setattr("neos75screen.screen.platform", platform)
    monkeypatch.setattr(fake_device, "BUILD", build)
    writes = []
    owner = threading.get_ident()

    def record(kind):
        writes.append((kind, threading.get_ident()))

    screen, wire = _dual(connect, monkeypatch, feature=lambda _: record("feature"), control=record)
    assert screen.hello().dual_hid and screen.dual_hid_active
    assert screen.set_pages(3) == 0
    jpeg = encode_jpeg(gradient((480, 360)))
    for send in (lambda: screen.cache_page(1, jpeg), lambda: screen.show_jpeg(jpeg),
                 lambda: screen.show_region(encode_jpeg(gradient((320, 64))), 16, 16)):
        writes.clear()
        assert send().shown
        data = [(kind, thread) for kind, thread in writes if kind in
                (c.RT_DUAL_START, "feature", c.RT_DUAL_SIDE, c.RT_DUAL_COMMIT)]
        assert len(data) >= 4
        assert data == [(c.RT_DUAL_START, owner)] + [("feature", owner)] * (len(data) - 3) + [
            (c.RT_DUAL_SIDE, owner), (c.RT_DUAL_COMMIT, owner)]
    trace = screen.display_trace()
    assert screen.dual_hid_frames == 3 and trace["cache_confirmed"] == 1
    assert trace["dual_confirmed"] == trace["confirmed"] == 2 and trace["first_error"] is None
    assert not any(r[0] == c.BA for r in wire.written)


@pytest.mark.parametrize("fail_serial", [False, True])
def test_windows_concurrent_failure_replays_once_serialized(connect, monkeypatch, fail_serial):
    import fake_device

    monkeypatch.setattr("neos75screen.screen.platform", "win32")
    monkeypatch.setattr(fake_device, "BUILD", "V1.0.3 Nov 11 2026 00:21:02")
    writes = []

    def feature(report):
        writes.append("feature")
        if writes.count(c.RT_DUAL_START) == 1 or fail_serial:
            raise OSError("simulated Feature failure")

    screen, wire = _dual(connect, monkeypatch, feature=feature, control=writes.append)
    assert not screen.dual_hid_serialized
    screen.frame_page = 2
    assert _frame(screen).shown
    starts = [r for r in wire.written if r[:2] == b"\xa5\x3b" and r[5] == c.RT_DUAL_START]
    assert len(starts) == 2 and starts[0][10:14] != starts[1][10:14]
    assert starts[0][14:28] == starts[1][14:28] and starts[1][27] == 3
    assert writes.index(c.RT_DUAL_ABORT) < writes.index(c.RT_DUAL_START, writes.index(c.RT_DUAL_START) + 1)
    assert screen.dual_hid_serialized and screen.dual_hid_concurrent_error
    assert screen.dual_hid_active == (not fail_serial)
    assert screen.hello().dual_hid and screen.dual_hid_serialized
    assert _frame(screen).shown
    if fail_serial:
        assert writes.count(c.RT_DUAL_START) == writes.count(c.RT_DUAL_ABORT) == 2
        assert screen.display_trace()["first_error"]["stage"] == "EP0 Feature 1/1"
        assert screen.dual_hid_error and screen.dual_hid_frames == 0
        assert sum(p.looks_like_ba_start(r) for r in wire.written) == 2
    else:
        assert writes.count(c.RT_DUAL_START) == 3 and writes.count(c.RT_DUAL_ABORT) == 1
        assert screen.dual_hid_error is None and screen.dual_hid_frames == 2
        assert screen.display_trace()["first_error"] is None
        assert not any(r[0] == c.BA for r in wire.written)


def test_read_during_commit_and_count_only_confirmed_foreground_frames(connect, monkeypatch):
    busy, release = Event(), Event()

    def control(sub):
        if sub == c.RT_DUAL_COMMIT and not busy.is_set():
            busy.set()
            assert release.wait(5)

    screen, wire = _dual(connect, monkeypatch, control=control)
    trace = screen.display_trace()
    assert trace == dict(seq=0, stage="idle", channel="none", bytes=0, confirmed=0, dual_confirmed=0,
                         cache=False, cache_confirmed=0, first_ms=None, first_error=None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sending = pool.submit(screen.cache_page, 0, encode_jpeg(gradient((480, 360))))
        try:
            assert busy.wait(2)
            before = len(wire.written)
            pending = pool.submit(screen.display_trace).result(timeout=1)
            assert len(wire.written) == before
            assert pending["stage"] == "EP2 COMMIT" and pending["channel"] == "dual"
            assert pending["cache"] and pending["cache_confirmed"] == pending["confirmed"] == 0
        finally:
            release.set()
        assert sending.result(timeout=2).shown
    cached = screen.display_trace()
    assert cached["cache_confirmed"] == 1 and cached["first_ms"] is None
    assert cached["dual_confirmed"] == cached["confirmed"] == 0
    assert _frame(screen).shown
    shown = screen.display_trace()
    assert shown["seq"] == 2 and shown["bytes"] == 2048 + 9 and not shown["cache"]
    assert shown["stage"] == "FRAME_DONE" and shown["channel"] == "dual"
    assert shown["confirmed"] == shown["dual_confirmed"] == 1 and shown["first_ms"] >= 0
    assert shown["first_error"] is None
    screen.use_dual_hid = False
    assert _frame(screen).shown
    replay = screen.display_trace()
    assert replay["channel"] == "ba" and replay["confirmed"] == 2 and replay["dual_confirmed"] == 1
    assert replay["first_ms"] == shown["first_ms"]


@pytest.mark.parametrize("lane,stage", [
    ("feature", "EP0 Feature 1/1"), ("side", "EP2 Side 1/1"), ("commit", "EP2 COMMIT"),
])
def test_first_error_survives_successful_ba_replay_without_exposing_data(connect, monkeypatch, lane, stage):
    error = OSError("private-image-on-disk.jpg")
    error.winerror = 31

    def feature(_):
        if lane == "feature":
            raise error

    def control(sub):
        if (lane, sub) in (("side", c.RT_DUAL_SIDE), ("commit", c.RT_DUAL_COMMIT)):
            raise error

    screen, _ = _dual(connect, monkeypatch, feature=feature, control=control)
    assert _frame(screen).shown
    trace = screen.display_trace()
    expected = dict(seq=1, stage=stage, kind="OSError", winerror=31)
    assert trace["first_error"] == expected and "private" not in json.dumps(trace)
    assert trace["channel"] == "ba" and trace["seq"] == trace["confirmed"] == 1
    assert trace["dual_confirmed"] == 0
    trace["first_error"].clear()
    assert _frame(screen).shown
    assert screen.display_trace()["first_error"] == expected
    assert screen.display_trace()["seq"] == 2


def test_enter_failure_is_not_a_channel_attempt(connect, monkeypatch):
    def fail(sub):
        if sub == c.RT_ENTER:
            raise OSError("HID write failed")

    screen, _ = _dual(connect, monkeypatch, control=fail)
    with pytest.raises(OSError):
        _frame(screen)
    trace = screen.display_trace()
    assert trace["first_error"] == dict(seq=1, stage="ENTER", kind="OSError", winerror=None)
    assert trace["channel"] == "none" and trace["confirmed"] == 0 and trace["first_ms"] is None


def test_unconfirmed_status_hidden_and_rejection_are_not_successes(connect):
    missing, _, _ = connect(send_events=False, keepalive=False)
    missing._timeouts = Timeouts(frame_done=0.02)
    assert _frame(missing).device_status.frames_ok == 1
    assert missing.display_trace()["first_error"]["kind"] == "Timeout"
    hidden, _, wire = connect(profile="v6", hide_on_frame=1, keepalive=False)
    assert _frame(hidden).hidden
    before = len(wire.written)
    assert _frame(hidden).hidden and len(wire.written) == before
    assert hidden.display_trace()["stage"] == "hidden" and hidden.display_trace()["first_error"] is None
    rejected, _, _ = connect(force_status=c.FRAME_DECODE_ERROR, keepalive=False)
    with pytest.raises(FrameRejected):
        _frame(rejected)
    assert rejected.display_trace()["first_error"]["kind"] == "FrameRejected"
    for screen in (missing, hidden, rejected):
        assert screen.display_trace()["confirmed"] == 0 and screen.display_trace()["first_ms"] is None


def test_stream_keeps_separate_in_flight_attempts(connect):
    screen, fake, _ = connect(buffers=2, decode_delay=0.02, keepalive=False)
    stats = screen.stream([gradient()] * 4)
    trace = screen.display_trace()
    assert fake.max_pending == 2
    assert stats.shown == trace["confirmed"] == trace["seq"] == 4
    assert trace["dual_confirmed"] == 0 and trace["channel"] == "ba"
    assert trace["first_ms"] >= 0 and trace["first_error"] is None
