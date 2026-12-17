"""Dual HID live frames through the compiled EP0 IRQ, HID producer and GUI.

USB registers are synthetic and LCD/JPEG hardware calls are stubbed. There
is no bus timing model. The emulator executes only one CPU context at a time,
even when the SDK sends concurrently.
"""
import os
from pathlib import Path
import struct
import sys
import threading
import zlib

import pytest
from PIL import Image

import test_ep0_bench as bench
from emulator import BUILD, Machine
import make_patch
from neos75screen import Screen, constants as c, dual, protocol as p
from neos75screen.imaging import encode_jpeg
from neos75screen.transport import MockTransport
from test_ep0_lab import assert_stall, get_descriptor
from test_hid_ep0 import ARM_OUT, ZERO_LENGTH_IN, descriptor, jpeg

FEATURE = bytes.fromhex("21 09 00 03 00 00 00 08")
COOKIE = 0x78563412


@pytest.fixture(scope="module", params=["release", "dual"], ids=["v6-default", "v5-experimental"])
def dual_build(tmp_path_factory, request):
    source = Path(os.getenv("NEOS75_USB_BUILD") or BUILD) / "neos75_rt_release.bin"
    snapshot = source.read_bytes().ljust(make_patch.APP_SIZE, b"\xff")
    target, stock, _ = make_patch.unpatch_to_stock(snapshot)
    directory = tmp_path_factory.mktemp(request.param)
    image, meta = make_patch.build(stock, request.param, directory)
    if request.param == "release":
        # Exercise the installed app's code path on this exact stock fingerprint.
        # Run all subsequent USB tests against its output and metadata.
        bundle = tmp_path_factory.mktemp("bundle")
        make_patch.compile_runtime(target, outdir=bundle / target.name)
        packaged = tmp_path_factory.mktemp("packaged")
        prebuilt, manifest = make_patch.apply_prebuilt(stock, packaged, base_dir=bundle)
        assert prebuilt == image and manifest["source"] == "prebuilt"
        assert manifest["sha256"] == meta["sha256"]
        return packaged, target, stock, prebuilt, manifest
    return directory, target, stock, image, meta


def test_dual_build_is_pinned_and_restorable(dual_build):
    _, target, stock, image, meta = dual_build
    snapshot = image.ljust(make_patch.APP_SIZE, b"\xff")
    if meta["variant"] == "release":
        assert meta["patch_version"] == 6
        assert meta["sha256"] == make_patch.approved_sha(target, stock)
        assert make_patch.ep0_variant(snapshot, target) is None
        assert (len(image), meta["sha256"]) in target.known_patch_images
    else:
        assert meta["variant"] == "dual" and meta["patch_version"] == 5
        assert (len(image), meta["sha256"]) == make_patch.ep0_fingerprint(stock, "dual")
        assert make_patch.ep0_variant(snapshot, target) == "dual"
    assert make_patch.unpatch_to_stock(snapshot) == (target, stock, "patched")


class Controller(bench.Controller):
    def interrupt(self, report):
        # These read-only strings come from the stock task outside the emulator.
        if report[:2] in (b"\x11\x01", b"\x11\x02"):
            text = "ZG06_2.31_V2.0" if report[1] == 1 else self.m.meta["build_string"]
            return [report[:2] + bytes(6) + text.encode()]
        before = len(self.m.sent)
        self.m.hid(report)
        for _ in range(8):
            self.m.gui()
            state = self.m.state()
            if state.tx_head == state.tx_tail and state.head == state.tail:
                return self.m.sent[before:]
        pytest.fail("GUI failed to drain the request and its replies")

    def feature(self, report):
        assert len(report) == 2048
        assert self.setup(FEATURE) == ARM_OUT
        for i in range(0, 2048, 64):
            assert self.out(report[i:i + 64]) == (ARM_OUT if i < 1984 else ZERO_LENGTH_IN)


class DualTransport(MockTransport):
    def __init__(self, device):
        super().__init__(device.interrupt)
        self.device = device
        self.cpu = threading.Lock()
        self.features = []

    def supports_dual_hid(self):
        return True

    def _write_feature(self, report):
        with self.cpu:
            self.features.append(report)
            self.device.feature(report)

    def _write_report(self, report):
        with self.cpu:
            super()._write_report(report)


@pytest.fixture
def device(dual_build, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(bench, "Machine", lambda variant, build_dir: Machine(dual_build[4]["variant"], build_dir=build_dir))
        controller = Controller(dual_build[0])
    return controller


@pytest.fixture
def active(device):
    device.interrupt(p.build_realtime(c.RT_ENTER))
    assert device.m.state().active
    return device


def test_dual_keeps_stock_identity_and_hid_endpoints(device):
    m = device.m
    identity = descriptor(m, 1, 18)
    config = descriptor(m, 2, 41)
    report = descriptor(m, 0x22, 34)
    assert get_descriptor(device, 1, 18) == identity
    assert get_descriptor(device, 2, 255) == config
    assert get_descriptor(device, 0x21, 9) == config[18:27]
    assert get_descriptor(device, 0x22, 34) == (
        report[:22] + bytes.fromhex("75 08 91 02 09 04 96 00 08 b1 02 c0"))
    assert device.setup() == []  # ordinary HID Output still goes to the original callback
    assert_stall(device.setup(FEATURE))
    hello = p.parse_hello(device.interrupt(p.build_realtime(c.RT_HELLO))[-1])
    assert hello.flags2 == 0x43F and hello.dual_hid
    assert hello.patch_version == m.meta["patch_version"]
    args = c.EP0_BENCH_MAGIC + struct.pack("<BII", 7, COOKIE, 32)
    assert device.interrupt(p.build_realtime(c.RT_EP0_BENCH, args))[-1][6] != 0


# Independent wire encoder for malformed packets and explicit IRQ interleavings.
# The end-to-end test uses the actual SDK and its allow-list throughout.
def start(stream, side, cookie=COOKIE, kind=c.STREAM_JPEG, tag=0, crc=None):
    total = len(stream)
    args = struct.pack("<4sIIIIBB", b"DHD1", cookie, total, zlib.crc32(stream) if crc is None else crc,
                       side, kind, tag)
    return p.build_realtime(c.RT_DUAL_START, args)


def feature_report(data, seq=0, cookie=COOKIE):
    assert 0 < len(data) <= 2036
    return (struct.pack("<4sII", b"DHF1", cookie, seq) + data).ljust(2048, b"\0")


def side_report(data, seq=0, cookie=COOKIE):
    return p.build_realtime(c.RT_DUAL_SIDE, struct.pack("<IH", cookie, seq) + data)


def finish(device, status=c.FRAME_SHOWN, cookie=COOKIE):
    replies = device.interrupt(p.build_realtime(c.RT_DUAL_COMMIT, struct.pack("<I", cookie)))
    done = [r for r in replies if p.is_frame_done(r)]
    assert len(done) == 1 and p.parse_frame_done(done[0]).status == status
    assert done[0][3] == 11 and done[0][11:15] == struct.pack("<I", cookie) and p.a5_checksum_ok(done[0])
    assert device.m.state().state == 0
    assert_stall(device.setup(FEATURE))


def expect_ack(device, report, cookie=COOKIE):
    replies = device.interrupt(report)
    assert len(replies) == 1 and p.a5_checksum_ok(replies[0])
    assert replies[0][5:11] == struct.pack("<BBI", report[5], 0, cookie)


def test_ep2_status_during_feature_stalls_before_any_decode(active, pixels):
    # Fault injection, not a USB timing model. The stock IRQ acknowledges DONE
    # before dispatch. If the shared status then identifies EP2 rather than EP0,
    # the compiled Feature handler must stall instead of using that payload.
    expect_ack(active, start(pixels, 51, kind=c.STREAM_RGB565))
    assert active.setup(FEATURE) == ARM_OUT
    active.writes.clear()
    active.m.uc.mem_write(bench.RX0, side_report(pixels[-51:]))
    active.put(bench.DEVIF, 0)
    active.put(bench.EPIF, 1 << 16)
    active.status = (64 << 22) | (2 << 16) | 1
    active.m.call("irq")
    assert_stall(active.writes)
    assert not active.m.decode_calls and not active.m.state().ok
    expect_ack(active, p.build_realtime(c.RT_DUAL_ABORT, struct.pack("<I", COOKIE)))


def test_feature_and_interrupt_interleave_with_gui_ticks(active, jpeg):
    m = active.m
    stream = p.build_jpeg_stream(jpeg, 480, 360)
    split = len(stream) - (65 * 51 + 17)
    assert split > 2 * 2036  # the test interleaves 66 OUT packets on each pipe
    expect_ack(active, start(stream, len(stream) - split))
    head, back = m.state().head, m.state().back
    tail = iter(enumerate(range(split, len(stream), 51)))
    for seq, pos in enumerate(range(0, split, 2036)):
        data = feature_report(stream[pos:min(pos + 2036, split)], seq)
        assert active.setup(FEATURE) == ARM_OUT
        for offset in range(0, 2048, 64):
            assert active.out(data[offset:offset + 64]) == (ARM_OUT if offset < 1984 else ZERO_LENGTH_IN)
            item = next(tail, None)
            if item is None:
                continue
            index, cursor = item
            report = side_report(stream[cursor:cursor + 51], index)
            if "FN_A5_ROUTE" in m.addrs and index % 2:
                # On the newer stock task A5 may bypass the generic parser.
                m.uc.mem_write(0x2000E000, report)
                m.uc.mem_write(0x2000F000, struct.pack("<III", len(report), 0, 0))
                assert m.call("rt_usb_a5", 0, 0, 0, 0x2000E000) == 0
            else:
                m.hid(report)
        # The original ring can hold 64 reports. One GUI pass drains 32.
        m.gui()
    assert next(tail, None) is None
    assert m.state().head == head + 66 == m.state().tail and not m.state().overflow_count
    assert not m.decode_calls and not m.state().ok
    finish(active)
    assert m.state().ok == 1 and m.state().front == back and m.state().canvas
    assert len(m.decode_calls) == 1
    ptr, size = m.decode_calls[0][:2]
    assert ptr % 4 == 0 and bytes(m.uc.mem_read(ptr, size)) == jpeg


@pytest.fixture
def pixels():
    return p.build_rgb565_stream(bytes(range(256)) * 4, 32, 16)


@pytest.mark.parametrize("side", [1, 51, 52, 1032])
def test_side_finishes_before_feature_even_with_an_unaligned_split(active, pixels, side):
    m = active.m
    expect_ack(active, start(pixels, side, kind=c.STREAM_RGB565))
    for seq, cursor in enumerate(range(len(pixels) - side, len(pixels), 51)):
        m.hid(side_report(pixels[cursor:cursor + 51], seq))
    m.gui()
    active.feature(feature_report(pixels[:-side]))
    assert not m.state().state and not m.state().ok
    finish(active)
    assert not m.decode_calls and m.state().ok == 1
    first = m.state().front + ((360 - 16) // 2 * 480 + (480 - 32) // 2) * 2
    assert bytes(m.uc.mem_read(first, 64)) == pixels[9:73]


@pytest.mark.parametrize("field,value", [
    ("cookie", 0), ("side", 0), ("side", 172800), ("side", 0xFFFFFFFF),
    ("total", 172801), ("total", 8), ("magic", b"test"), ("kind", 0x7F), ("tag", 9),
])
def test_invalid_start_never_enables_feature(active, field, value):
    args = dict(magic=b"DHD1", cookie=COOKIE, total=172800, side=1, kind=0x5A, tag=8)
    args[field] = value
    data = struct.pack("<4sIIIIBB", args["magic"], args["cookie"], args["total"],
                       0, args["side"], args["kind"], args["tag"])
    replies = active.interrupt(p.build_realtime(c.RT_DUAL_START, data))
    assert len(replies) == 1 and replies[0][5] == c.RT_DUAL_START and replies[0][6] != 0
    assert_stall(active.setup(FEATURE))
    assert not active.m.state().state and not active.m.decode_calls


@pytest.mark.parametrize("fault", ["missing", "cookie", "sequence", "checksum", "long", "empty", "crc"])
def test_commit_requires_exact_side_data_and_combined_crc(active, pixels, fault):
    expect_ack(active, start(pixels, 1, kind=c.STREAM_RGB565, crc=zlib.crc32(pixels) ^ int(fault == "crc")))
    active.feature(feature_report(pixels[:-1]))
    data = pixels[-1:]
    if fault in ("long", "empty"):
        data = data * 2 if fault == "long" else b""
    side = bytearray(side_report(data, int(fault == "sequence"), COOKIE + int(fault == "cookie")))
    if fault == "checksum":
        side[4 + side[3]] ^= 1
    if fault != "missing":
        active.m.hid(bytes(side))
    finish(active, 3)
    assert not active.m.state().ok and not active.m.decode_calls


@pytest.mark.parametrize("fault", ["partial", "cookie", "sequence", "magic", "short", "length",
                                   "padding", "missing-padding", "setup"])
def test_invalid_feature_or_incomplete_data_never_display(active, pixels, fault):
    expect_ack(active, start(pixels, 1, kind=c.STREAM_RGB565))
    active.m.hid(side_report(pixels[-1:]))
    report = feature_report(pixels[:-1], int(fault == "sequence"), COOKIE + int(fault == "cookie"))
    if fault == "magic":
        report = b"test" + report[4:]
    if fault == "length":
        assert_stall(active.setup(FEATURE[:6] + struct.pack("<H", 1024)))
    else:
        assert active.setup(FEATURE) == ARM_OUT
        if fault in ("padding", "missing-padding"):
            for i in range(0, 1984, 64):
                assert active.out(report[i:i + 64]) == ARM_OUT
            if fault == "padding":
                assert_stall(active.out(report[1984:-1] + b"\x01"))
        elif fault in ("partial", "short", "setup"):
            assert active.out(report[:64]) == ARM_OUT
            if fault == "short":
                assert_stall(active.out(report[64:127]))
            if fault == "setup":
                assert_stall(active.setup(FEATURE))
        else:
            assert_stall(active.out(report[:64]))
    finish(active, 3)
    assert not active.m.state().ok and not active.m.decode_calls


@pytest.mark.parametrize("action", ["abort", "timeout", "ba-start"])
def test_cancel_mid_feature_then_send_another_frame(active, pixels, action):
    m = active.m
    expect_ack(active, start(pixels, 1, kind=c.STREAM_RGB565))
    assert active.setup(FEATURE) == ARM_OUT
    assert active.out(feature_report(pixels[:-1])[:64]) == ARM_OUT
    if action == "abort":
        expect_ack(active, p.build_realtime(c.RT_DUAL_ABORT, struct.pack("<I", COOKIE)))
    elif action == "timeout":
        m.advance(3001)
    else:
        # A fresh legacy BA start supersedes a partial dual frame.
        for part in p.split_ba_packets(c.STREAM_RGB565, pixels):
            active.interrupt(part.report)
    assert sum(p.is_frame_done(r) for r in m.sent) == int(action == "ba-start")
    assert not m.state().state and not m.state().overflow_count
    cookie = COOKIE + 1
    # The next command is on EP2. No intervening EP0 SETUP can clear stale
    # state from the incomplete DATA phase of the previous frame.
    expect_ack(active, start(pixels, 1, cookie=cookie, kind=c.STREAM_RGB565), cookie)
    if action == "abort":
        # A late OUT from the abandoned transfer must neither feed the stock
        # callback nor count against the newly started session.
        assert_stall(active.out(bytes(64)))
    active.feature(feature_report(pixels[:-1], cookie=cookie))
    m.hid(side_report(pixels[-1:], cookie=cookie))
    finish(active, cookie=cookie)
    assert m.state().ok == 1 + int(action == "ba-start")


def test_interrupt_only_tail_keeps_the_frame_alive(active, pixels):
    expect_ack(active, start(pixels, 52, kind=c.STREAM_RGB565))
    active.feature(feature_report(pixels[:-52]))
    active.m.advance(1700)
    active.interrupt(side_report(pixels[-52:-1]))
    active.m.advance(1700)
    active.interrupt(side_report(pixels[-1:], 1))
    finish(active)


@pytest.mark.parametrize("pages,status", [(1, 5), (2, 7)])
def test_knob_turn_mid_frame_drops_hidden_or_stale_page(active, pixels, pages, status):
    m = active.m
    active.interrupt(p.build_realtime(c.RT_SET_PAGES, bytes([pages])))
    expect_ack(active, start(pixels, 1, kind=c.STREAM_RGB565, tag=1))
    assert active.setup(FEATURE) == ARM_OUT
    report = feature_report(pixels[:-1])
    assert active.out(report[:64]) == ARM_OUT
    m.inject_knob(1)
    m.gui()
    assert bool(m.state().active) == (pages == 2)
    first = bytes(m.uc.mem_read(m.addrs["ADDR_RX"], len(pixels) + 3))
    for i in range(64, 2048, 64):
        assert active.out(report[i:i + 64]) == (ARM_OUT if i < 1984 else ZERO_LENGTH_IN)
    m.hid(side_report(pixels[-1:]))
    finish(active, status)
    if pages == 1:
        assert bytes(m.uc.mem_read(m.addrs["ADDR_RX"], len(pixels) + 3)) == first
    assert sum(p.is_frame_done(r) for r in m.sent) == 1
    assert not m.state().ok and not m.decode_calls


def test_ring_overflow_cancels_without_presenting_a_partial_frame(active):
    m = active.m
    stream = bytes(65 * 51 + 1)
    expect_ack(active, start(stream, len(stream) - 1))
    active.feature(feature_report(stream[:1]))
    for i in range(65):
        m.hid(side_report(bytes(51), i))
    m.gui()
    assert m.state().overflow_count == 1 and m.state().head == m.state().tail
    assert_stall(active.setup(FEATURE))
    assert not m.decode_calls and not m.state().ok


def test_maximum_split_does_not_write_padding_or_cross_rx_boundary(active):
    m = active.m
    base = m.addrs["ADDR_RX"]
    end = base + 172804
    sentinel = b"\xA6" * 16
    for addr in (base - 16, end):
        m.uc.mem_write(addr, sentinel)
    stream = bytes(range(256)) * 675
    assert len(stream) == 172800
    expect_ack(active, start(stream, 1))
    # Write the side first. The last zero-padded Feature must not touch it.
    active.interrupt(side_report(stream[-1:]))
    for seq, pos in enumerate(range(0, len(stream) - 1, 2036)):
        active.feature(feature_report(stream[pos:min(pos + 2036, len(stream) - 1)], seq))
    assert bytes(m.uc.mem_read(base + 3, len(stream))) == stream
    for addr in (base - 16, end):
        assert bytes(m.uc.mem_read(addr, 16)) == sentinel
    # Valid CRC but invalid image grammar. No bogus input may reach JPEG.
    finish(active, 3)
    assert not m.decode_calls


@pytest.mark.parametrize("channel", ["feature", "side"])
def test_sdk_aborts_failed_write_then_starts_a_fresh_frame(active, pixels, monkeypatch, channel):
    transport = DualTransport(active)
    frame = dual.build_frame(c.STREAM_RGB565, pixels, cookie=COOKIE)

    def broken_feature(report):
        with transport.cpu:
            assert active.setup(FEATURE) == ARM_OUT
            assert active.out(report[:64]) == ARM_OUT
        raise OSError("simulated Feature failure")

    def broken_side(report):
        if report[5] == c.RT_DUAL_SIDE:
            raise OSError("simulated side failure")
        DualTransport._write_report(transport, report)

    with monkeypatch.context() as patch:
        if channel == "feature":
            patch.setattr(transport, "_write_feature", broken_feature)
        else:
            patch.setattr(transport, "_write_report", broken_side)
        with pytest.raises(OSError, match="simulated"):
            dual.transfer(transport, frame, 0.5, 0.5)
    assert transport.written[-1] == frame.abort and frame.commit not in transport.written
    assert not any(p.is_frame_done(r) for r in active.m.sent)
    retry = dual.build_frame(c.STREAM_RGB565, pixels, cookie=COOKIE + 1)
    assert dual.transfer(transport, retry, 0.5, 0.5).shown
    assert active.m.state().ok == 1


def test_sdk_ignores_unrelated_or_corrupted_replies(active, pixels, monkeypatch):
    transport = DualTransport(active)
    frame = dual.build_frame(c.STREAM_RGB565, pixels, cookie=COOKIE)

    def write(report):
        if report == frame.start:
            transport.inject(p.build_realtime(c.RT_DUAL_START, struct.pack("<BI", 3, COOKIE + 1)))
        if report == frame.commit:
            fields = struct.pack("<BHH", 3, 998, 1)
            transport.inject(p.build_realtime(c.RT_EVENT_FRAME_DONE, fields))
            transport.inject(p.build_realtime(c.RT_EVENT_FRAME_DONE, fields + struct.pack("<I", COOKIE + 1)))
            bad = bytearray(p.build_realtime(c.RT_EVENT_FRAME_DONE, fields + struct.pack("<I", COOKIE)))
            bad[4 + bad[3]] ^= 1
            transport.inject(bytes(bad))
        DualTransport._write_report(transport, report)

    monkeypatch.setattr(transport, "_write_report", write)
    done = dual.transfer(transport, frame, 0.5, 0.5)
    assert done.shown and done.seq == 1


def test_default_channel_for_installed_build_including_page_cache(device, jpeg):
    transport = DualTransport(device)
    m = device.m
    with Screen.open(transport, keepalive=False) as screen:
        serial = m.meta["variant"] == "release" and (
            sys.platform == "darwin" or m.meta["target"] == "cloud_20260906_2047")
        assert screen.capabilities.dual_hid and screen.dual_hid_active
        assert screen.dual_hid_serialized == serial
        screen.ack_window = 3
        assert screen.set_pages(3) == 0
        assert screen.cache_page(1, jpeg).shown
        assert screen.show_jpeg(jpeg).shown
        trace = screen.display_trace()
        assert trace["confirmed"] == trace["cache_confirmed"] == 1
        assert trace["dual_confirmed"] == 1 and trace["first_error"] is None
        assert transport.features and not any(r[0] == c.BA for r in transport.written)
        if serial:
            assert sum(r[:2] == b"\xA5\x3B" and r[5] == c.RT_DUAL_SIDE for r in transport.written) == 2
        assert [r[3] for r in m.sent if p.is_frame_done(r)] == [11, 11]
        ptr, size = m.decode_calls[-1][:2]
        assert bytes(m.uc.mem_read(ptr, size)) == jpeg


def test_sdk_selects_both_paths_and_receives_one_done(device, jpeg):
    transport = DualTransport(device)
    m = device.m
    with Screen(transport, keepalive=False) as screen:
        assert screen.hello().flags2 == 0x43F
        result = screen.show_jpeg(jpeg)
        assert result.shown and result.seq == 1
        assert transport.features and all(len(report) == 2048 for report in transport.features)
        commands = [report[5] for report in transport.written if report[:2] == b"\xA5\x3B"]
        assert commands.count(c.RT_DUAL_START) == commands.count(c.RT_DUAL_COMMIT) == 1
        assert c.RT_DUAL_SIDE in commands and c.RT_DUAL_ABORT not in commands
        assert not any(report[0] == c.BA for report in transport.written)
        assert sum(p.is_frame_done(r) for r in m.sent) == 1
        ptr, size = m.decode_calls[0][:2]
        assert bytes(m.uc.mem_read(ptr, size)) == jpeg
        # Small transfers retain BA and the original short completion event.
        assert screen.show_rgb565(bytes(32), width=4, height=4).shown
        assert any(report[0] == c.BA for report in transport.written)
        assert [r[3] for r in m.sent if p.is_frame_done(r)] == [11, 7]
    assert not m.state().active and not m.state().overflow_count


def test_screen_retries_the_same_frame_over_ba_after_feature_failure(device, jpeg, monkeypatch):
    transport = DualTransport(device)
    m = device.m

    def interrupt_feature(report):
        with transport.cpu:
            assert device.setup(FEATURE) == ARM_OUT
            assert device.out(report[:64]) == ARM_OUT
        raise OSError("simulated partial Feature write")

    def inject_late_done(report):
        if p.looks_like_ba_start(report):
            # A tagged completion from a cancelled frame cannot satisfy a
            # legacy BA upload, even if it arrives just before the start ACK.
            fields = struct.pack("<BHHI", c.FRAME_TOO_LARGE, 999, 0, COOKIE)
            transport.inject(p.build_realtime(c.RT_EVENT_FRAME_DONE, fields))
        DualTransport._write_report(transport, report)

    monkeypatch.setattr(transport, "_write_feature", interrupt_feature)
    monkeypatch.setattr(transport, "_write_report", inject_late_done)
    with Screen(transport, keepalive=False) as screen:
        assert screen.hello().dual_hid and screen.dual_hid_active
        assert screen.show_jpeg(jpeg).shown
        assert not screen.dual_hid_active and screen.dual_hid_error
        ptr, size = m.decode_calls[0][:2]
        assert bytes(m.uc.mem_read(ptr, size)) == jpeg
        assert screen.show_rgb565(bytes(1024), width=32, height=16).shown
        commands = [r[5] for r in transport.written if r[:2] == b"\xA5\x3B"]
        retries = int(sys.platform == "win32" and m.meta["variant"] == "release"
                      and m.meta["target"] != "cloud_20260906_2047")
        assert commands.count(c.RT_DUAL_START) == commands.count(c.RT_DUAL_ABORT) == 1 + retries
        assert c.RT_DUAL_COMMIT not in commands
        assert sum(p.looks_like_ba_start(r) for r in transport.written) == 2
        assert len(m.decode_calls) == 1 and m.state().ok == 2 and not m.state().errors
        assert not screen.dual_hid_frames


def test_release_can_confirm_without_ever_opening_a_host_page(device):
    m = device.m
    m.gui()
    m.set("gui_ticks", 1000)
    m.advance(61000)
    m.gui()
    m.gui()
    assert not m.state().active
    expected = int(m.meta["variant"] == "release")
    assert m.state().confirmed == expected
    assert m.calls.count(m.addrs["FN_TRIAL_CONFIRM"]) == expected


def test_confirmation_waits_until_the_transfer_is_idle(active):
    m = active.m
    m.gui()
    m.set("gui_ticks", 1000)
    m.advance(59000)
    # Re-enter if the simulated host timeout was reached during the long gap.
    active.interrupt(p.build_realtime(c.RT_ENTER))
    expect_ack(active, start(bytes(1024), 50))
    m.advance(1100)
    assert not m.state().confirmed
    active.interrupt(p.build_realtime(c.RT_DUAL_ABORT, struct.pack("<I", COOKIE)))
    m.gui()
    assert m.state().confirmed == int(m.meta["variant"] == "release")


def test_cache_and_regions_realign_and_old_trial_waits_for_display(device, jpeg):
    m = device.m
    m.gui()
    m.set("gui_ticks", 1000)
    m.advance(61000)
    assert m.state().confirmed == int(m.meta["variant"] == "release")
    device.interrupt(p.build_realtime(c.RT_ENTER))
    tile = encode_jpeg(Image.new("RGB", (16, 16), "blue"))
    frames = (p.build_cache_stream(jpeg, 0), p.build_jpeg_stream(jpeg, 480, 360),
              p.build_region_stream(tile, 32, 16, 16, 16),
              p.build_batch_region_stream([(16, 32, 16, 16, tile), (32, 48, 16, 16, tile)]),
              p.build_solid_fill_stream([(0, 0, 8, 8, 0x7143)]))
    for i, stream in enumerate(frames):
        cookie = COOKIE + i
        expect_ack(device, start(stream, 1, cookie=cookie), cookie)
        for seq, pos in enumerate(range(0, len(stream) - 1, 2036)):
            device.feature(feature_report(stream[pos:min(pos + 2036, len(stream) - 1)], seq, cookie))
        m.hid(side_report(stream[-1:], cookie=cookie))
        finish(device, cookie=cookie)
        assert m.state().rx_off == (0, 3, 2, 0, 0)[i]
        assert bytes(m.uc.mem_read(m.addrs["ADDR_RX"] + m.state().rx_off, len(stream))) == stream
        assert m.state().confirmed == int(m.meta["variant"] == "release" or i > 0)
        if i == 0:
            assert m.state().cache_len[0] == len(jpeg) and not m.decode_calls
    assert m.calls.count(m.addrs["FN_TRIAL_CONFIRM"]) == 1
    assert len(m.decode_calls) == 4 and all(call[0] % 4 == 0 for call in m.decode_calls)
    assert bytes(m.uc.mem_read(m.state().front, 16)) == b"\x43\x71" * 8
