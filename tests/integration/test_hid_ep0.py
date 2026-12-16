"""Offline USB HID feasibility experiment. No device access or firmware modifications.

Execute the stock descriptor and control-request routines from a V5 build. The
bridge fixture models missing SET_REPORT glue in Python, with a synthetic USB register
window and serialized delivery. It cannot measure USB scheduling or throughput.
"""
import io
import os
import struct
import sys
from pathlib import Path
from typing import NamedTuple

import pytest
from PIL import Image
from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_R0

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "firmware" / "tests"))
from emulator import Machine
from neos75screen import Screen, protocol
from neos75screen.transport import MockTransport


class Layout(NamedTuple):
    scatter: int       # compressed initialized data entry
    bind: int          # part of USB init that registers descriptors and callbacks
    setup: int         # SETUP dispatcher
    hid_class: int
    ctrl_out: int
    ctrl_state: int    # expected length, destination, bytes received


LAYOUTS = {
    "factory_20260906_2318": Layout(0x4845C, 0xB312, 0xB4C4, 0x9390, 0xAFB0, 0x20003AF0),
    "cloud_20260906_2047":   Layout(0x481B0, 0xB31E, 0xB4D0, 0x9390, 0xAFBC, 0x20003AC8),
    "beta_20261111_0021":    Layout(0x66180, 0xB332, 0xB4E4, 0x93B0, 0xAFD0, 0x20003AF0),
}
TX0, RX0, TXCR0, TXLEN0, RXCR0, RXSR, SETUP = (
    0x40005000, 0x40009000, 0x40009400, 0x4000940C, 0x40009500, 0x4000961C, 0x40009700
)
ARM_OUT = [(RXCR0, 4), (RXCR0, 8)]
ZERO_LENGTH_IN = [(TXCR0, 4), (TXLEN0, 0), (TXCR0, 8)]


@pytest.fixture
def usb():
    return init_usb(Machine("release", build_dir=os.getenv("NEOS75_USB_BUILD")))


def init_usb(m):
    layout = LAYOUTS[m.meta["target"]]
    m.uc.mem_map(TX0, 0x1000)
    m.uc.mem_map(RX0, 0x1000)
    src, dst, size, unpack = struct.unpack("<4I", m.uc.mem_read(layout.scatter, 16))
    assert unpack == 0x8BA6
    # The USB routines have the same relative layout on all three targets.
    end_bind = layout.bind + 0x4E  # stop before the call into controller init
    for start, stop in [
        (unpack, 0x8BFC),
        (layout.hid_class, layout.hid_class + 0x4A),
        (layout.ctrl_out - 0x8C, layout.bind - 0x1BE),  # control IN/OUT and GET_DESCRIPTOR
        (layout.bind, end_bind),
        (layout.setup - 0x1C, layout.setup + 0x170),  # SETUP and FIFO helpers, excluding IRQ
    ]:
        m.allowed_exec.update(range(start, stop, 2))
    m.symbols.update(unpack=unpack, setup=layout.setup, ctrl_out=layout.ctrl_out,
                     arm_out=layout.setup + 0x8C, send_in=layout.setup + 0xF8)
    m.call("unpack", src, dst, size)
    m.uc.emu_start(layout.bind | 1, end_bind, count=64)
    assert m.uc.reg_read(UC_ARM_REG_PC) == end_bind
    return m


def watch_control_writes(m):
    writes = []
    m.uc.hook_add(UC_HOOK_MEM_WRITE, lambda uc, op, addr, n, value, _: writes.append((addr, value)),
                  begin=TXCR0, end=RXCR0 + 3)
    return writes


def dispatch_setup(m, bm_request_type, request, value, length):
    m.uc.mem_write(SETUP, struct.pack("<BBHHH", bm_request_type, request, value, 0, length))
    m.call("setup")


def descriptor(m, kind, length):
    dispatch_setup(m, 0x81 if kind == 0x22 else 0x80, 6, kind << 8, length)
    assert struct.unpack("<I", m.uc.mem_read(TXLEN0, 4))[0] == length
    return bytes(m.uc.mem_read(TX0, length))


def test_enumerated_hid_interface(usb):
    device = descriptor(usb, 1, 18)
    assert struct.unpack_from("<BHH", device, 7) == (64, 0x5542, 1)
    config = descriptor(usb, 2, 41)
    assert config[4] == 1  # one interface
    assert tuple(config[11:15]) == (0, 0, 2, 3)  # IF0, alt 0, two endpoints, HID
    assert [struct.unpack_from("<BBHB", config, pos + 2) for pos in (27, 34)] == [
        (0x82, 3, 64, 1), (0x02, 3, 64, 1)]
    assert struct.unpack_from("<BH", config, 24) == (0x22, 34)
    report = descriptor(usb, 0x22, 34)
    assert report.startswith(bytes.fromhex("06 60 ff 09 61"))
    # Walk short items, so a byte in an item's value can't masquerade as a tag.
    fields, sizes = [], {}
    pos = 0
    while pos < len(report):
        item = report[pos]
        assert item != 0xFE
        pos += 1
        n = (0, 1, 2, 4)[item & 3]
        value = int.from_bytes(report[pos:pos + n], "little")
        pos += n
        tag = item & 0xFC
        if tag in (0x74, 0x94):  # Report Size, Report Count
            sizes[tag] = value
        assert tag != 0x84  # no Report ID
        if tag in (0x80, 0x90, 0xB0):  # Input, Output, Feature
            fields.append((tag, sizes[0x74] * sizes[0x94]))
    assert fields == [(0x80, 512), (0x90, 512)]


@pytest.mark.parametrize("report_type", [2, 3], ids=["output", "feature"])
def test_stock_set_report_does_not_prepare_data(usb, report_type):
    layout = LAYOUTS[usb.meta["target"]]
    writes = watch_control_writes(usb)
    callbacks = []
    usb.uc.hook_add(UC_HOOK_CODE, lambda uc, addr, size, _: callbacks.append(addr),
                    begin=layout.hid_class, end=layout.hid_class)
    dispatch_setup(usb, 0x21, 9, report_type << 8, 64)
    assert callbacks == [layout.hid_class]
    assert bytes(usb.uc.mem_read(layout.ctrl_state, 12)) == bytes(12)
    assert not any(addr == RXCR0 for addr, _ in writes)
    # Feature isn't advertised. Its callback schedules only a zero-length IN.
    assert writes == (ZERO_LENGTH_IN if report_type == 3 else [])
    assert usb.state().head == 0


@pytest.fixture
def bridge(usb):
    """Model an Output callback and completion handler with no backpressure."""
    layout = LAYOUTS[usb.meta["target"]]
    scratch = 0x2000E100  # emulator-only RAM, no allocation claim for hardware
    writes = watch_control_writes(usb)

    def model_set_report():
        request = usb.uc.mem_read(usb.uc.reg_read(UC_ARM_REG_R0), 8)
        assert struct.unpack("<BBHHH", request) == (0x21, 9, 0x0200, 0, 64)
        usb.uc.mem_write(layout.ctrl_state, struct.pack("<III", 64, scratch, 0))
        return 0

    usb.stubs[layout.hid_class] = model_set_report

    def deliver(report):
        # MockTransport ran PacketGuard. Only model active, ordered BA reports.
        assert usb.state().active and len(report) == 64 and report[0] == 0xBA
        writes.clear()
        dispatch_setup(usb, 0x21, 9, 0x0200, 64)
        usb.call("arm_out")
        assert writes == ARM_OUT
        usb.uc.mem_write(RX0, report)
        usb.uc.mem_write(RXSR, struct.pack("<I", len(report) << 22))
        usb.call("ctrl_out")
        assert struct.unpack("<III", usb.uc.mem_read(layout.ctrl_state, 12)) == (64, scratch + 64, 64)
        assert bytes(usb.uc.mem_read(scratch, 64)) == report
        usb.uc.mem_write(layout.ctrl_state, bytes(12))
        usb.call("send_in", 0, 0, 0)
        assert writes == ARM_OUT + ZERO_LENGTH_IN
        # Serialized hand-off on the HID producer, never a second ring writer in an ISR.
        usb.call("rt_ba", scratch, 64, 0x0C)
        return []

    return deliver


@pytest.fixture
def jpeg():
    buf = io.BytesIO()
    image = Image.new("RGB", (480, 360))
    image.putdata([(x % 256, y % 256, (x ^ y) % 256) for y in range(360) for x in range(480)])
    image.save(buf, "JPEG", quality=85)
    assert len(buf.getvalue()) > 8192
    return buf.getvalue()


def test_modeled_ep0_bridge_carries_multiblock_frame(usb, bridge, jpeg):
    def respond(report):
        before = len(usb.sent)
        if report[0] == 0xBA:
            bridge(report)
        else:
            usb.hid(report)
        for _ in range(3):
            usb.gui()
        return usb.sent[before:]

    screen = Screen(MockTransport(respond), keepalive=False)
    screen.hello()
    screen.enter()
    assert screen.show_jpeg(jpeg).shown
    assert usb.state().overflow_count == 0
    ptr, length = usb.decode_calls[-1][:2]
    assert bytes(usb.uc.mem_read(ptr, length)) == jpeg
    screen.leave()


def test_modeled_burst_needs_backpressure(usb, bridge, jpeg):
    """One GUI pass frees only 32 entries. A USB status IN isn't a BA delivery guarantee."""
    usb.control(2)
    stream = protocol.build_jpeg_stream(jpeg, 480, 360)
    packets = protocol.split_ba_packets(0x5A, stream)

    transport = MockTransport(bridge)
    with transport.stream_session():
        for packet in packets[:64]:
            transport.write(packet.report)
        assert usb.state().head - usb.state().tail == 64
        usb.gui()
        assert usb.state().head - usb.state().tail == 32
        for packet in packets[64:96]:
            transport.write(packet.report)
        assert usb.state().overflow_count == 0
        transport.write(packets[96].report)
        assert usb.state().overflow_count == 1
    usb.gui()
    assert usb.state().last_error == 4 and not usb.decode_calls
