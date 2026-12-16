"""The display extension is separate from the four receive-only benchmark builds."""
import struct
import zlib

import pytest

from fake_device import FakeScreen
from neos75screen import Screen, constants as c, dual, protocol as p
from neos75screen.screen import Timeouts
from neos75screen.transport import MockTransport


@pytest.mark.parametrize("size", [9, 512, 2036, 2037, 2087, 2173, 2174, 4346, 65536, 172800])
@pytest.mark.parametrize("serialized", [False, True])
def test_split_reassembles_once(size, serialized):
    stream = bytes(i % 251 for i in range(size))
    f = dual.build_frame(c.STREAM_JPEG, stream, 8, cookie=7, serialized=serialized)
    magic, cookie, length, crc, tail, kind, tag = struct.unpack_from(c.DUAL_START_FORMAT, f.start, 6)
    assert (magic, cookie, length, crc, kind, tag) == (b"DHD1", 7, size, zlib.crc32(stream), 0x5a, 8)
    assert f.features and f.sides and 0 < tail < size
    if serialized:
        assert len(f.sides) == 1 and tail == min(51, size - 1)
    assert all(len(r) == 2048 for r in f.features)
    head = b"".join(r[12:] for r in f.features)
    assert not any(head[size-tail:])
    assert head[:size-tail] + b"".join(r[12:r[3]+4] for r in f.sides) == stream


@pytest.mark.parametrize("size,kind,tag", [(8, 90, 0), (172801, 90, 0), (100, 90, 9),
                                            (100, 0xb0, 1), (100, 0xfc, 1)])
def test_reject_invalid_frame(size, kind, tag):
    with pytest.raises(ValueError):
        dual.build_frame(kind, bytes(size), tag)


@pytest.mark.parametrize("flags,host,enabled", [(n, True, True) for n in (63, 127, 255, 511, 1023)]
                         + [(1087, False, True), (1087, True, False)])
def test_old_firmware_missing_descriptor_and_opt_out_never_send_dual(flags, host, enabled):
    fake = FakeScreen(profile="v5")
    fake.flags2 = flags
    t = MockTransport(fake)
    t.supports_dual_hid = lambda: host
    fake.attach(t)
    try:
        with Screen.open(t, keepalive=False) as screen:
            screen.use_dual_hid = enabled
            assert not screen.dual_hid_active
            assert screen.show_rgb565(bytes(2048), width=32, height=32).shown
            assert any(r[0] == c.BA for r in t.written)
            assert not any(r[0] == c.A5 and r[5] == c.RT_DUAL_START for r in t.written)
    finally:
        fake.stop()


@pytest.mark.parametrize("fault", ["missing_start", "missing_done", "bad_crc", "busy", "wrong_cookie"])
def test_no_confirmation_replays_over_ba_and_disables_dual(fault):
    fake = FakeScreen(profile="v5")
    fake.flags2 = c.FLAGS2_V5 | c.FLAG2_DUAL_HID

    def respond(report):
        if report[0] == c.A5:
            sub = report[5]
            if sub == c.RT_DUAL_START:
                if fault == "missing_start":
                    return []
                return [p.build_realtime(sub, b"\x00" + report[10:14])]
            if sub == c.RT_DUAL_ABORT:
                return [p.build_realtime(sub, b"\x00" + report[6:10])]
            if sub == c.RT_DUAL_SIDE:
                return []
            if sub == c.RT_DUAL_COMMIT:
                if fault == "missing_done":
                    return []
                status = {"bad_crc": 3, "busy": 4}.get(fault, 1)
                key = bytes(4) if fault == "wrong_cookie" else report[6:10]
                return [p.build_realtime(16, struct.pack("<BHH", status, 17, 10) + key)]
        return fake(report)

    t = MockTransport(respond)
    t.supports_dual_hid = lambda: True
    t._write_feature = lambda data: None
    fake.attach(t)
    try:
        with Screen.open(t, timeouts=Timeouts(reply=0.05, frame_done=0.05), keepalive=False) as screen:
            assert screen.dual_hid_active
            for _ in range(2):
                assert screen.show_rgb565(bytes(2048), width=32, height=32).shown
            assert screen.dual_hid_error and not screen.dual_hid_active
            assert screen.dual_hid_frames == 0 and fake.frames_ok == 2
            assert sum(r[0] == c.A5 and r[5] == c.RT_DUAL_START for r in t.written) == 1
    finally:
        fake.stop()
