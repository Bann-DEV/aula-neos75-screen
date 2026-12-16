"""Offline Bulk variant. Execute the patched USB startup and IRQ in Unicorn.

Registers are synthetic. These checks cover the firmware, not bus scheduling,
actual link speed, PnP discovery or WinUSB binding.
"""
import os
from pathlib import Path
import struct
import zlib

import pytest
from unicorn import UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_PRIMASK, UC_ARM_REG_R0

import test_ep0_bench as bench
from emulator import BUILD, Machine
import make_patch
from neos75screen import constants as c, protocol as p
from test_ep0_lab import get_descriptor
from test_hid_ep0 import LAYOUTS, RX0, RXSR
from test_usb_composite import DEVIF, EPCFG, EPIE, EPIF, RXCR2, RXCR3, VENDOR


@pytest.fixture(scope="module")
def bulk_build(tmp_path_factory):
    source = Path(os.getenv("NEOS75_USB_BUILD") or BUILD) / "neos75_rt_release.bin"
    snapshot = source.read_bytes().ljust(make_patch.APP_SIZE, b"\xff")
    target, stock, _ = make_patch.unpatch_to_stock(snapshot)
    directory = tmp_path_factory.mktemp("bulk")
    image, meta = make_patch.build(stock, "bulk", directory)
    return directory, target, stock, image, meta


def test_bulk_build_is_pinned_and_restorable(bulk_build):
    _, target, stock, image, meta = bulk_build
    assert meta["variant"] == "bulk"
    assert (len(image), meta["sha256"]) == make_patch.ep0_fingerprint(stock, "bulk")
    snapshot = image.ljust(make_patch.APP_SIZE, b"\xff")
    assert make_patch.ep0_variant(snapshot, target) == "bulk"
    assert make_patch.unpatch_to_stock(snapshot) == (target, stock, "patched")


class BulkController(bench.Controller):
    def initialize(self):
        m = self.m
        layout = LAYOUTS[m.meta["target"]]
        info = m.uc.reg_read(UC_ARM_REG_R0)
        self.identity = bytes(m.uc.mem_read(self.read32(info + 4), 18))
        config = self.read32(info + 8)
        self.config = bytes(m.uc.mem_read(config, 41))
        # Resume at BL USBD_Init with the real registers left by the binder.
        # Let the stock code derive its serial from a stand-in hardware ID.
        m.uc.mem_map(0x40000000, 0x1000)
        self.put(0x40000080, 0x12345678)
        self.put(0x40000084, 0x9ABCDEF0)
        start, end = layout.bind + 0x4E, layout.bind + 0x18C
        m.allowed_exec.update(range(layout.bind - 0x1BE, layout.bind - 0x2A, 2))
        m.allowed_exec.update(range(start, end, 2))
        m.uc.emu_start(start | 1, end, count=10000)
        assert m.uc.reg_read(UC_ARM_REG_PC) == end
        assert bytes(m.uc.mem_read(config, 41)) == self.config
        assert self.read32(0x8174) == m.symbols["rt_bulk_irq"] | 1
        m.symbols["irq"] = self.read32(0x8174) & ~1
        self.event(1)  # SET_CONFIGURATION
        assert self.read32(RXCR2) == 8 and not self.read32(RXCR3) & 8

    def event(self, flags):
        self.put(DEVIF, flags)
        self.put(EPIF, 0)
        self.m.call("irq")
        self.put(DEVIF, 0)

    def send_bulk(self, report, success=True):
        self.put(DEVIF, 0)
        self.put(EPIF, 1 << 19)
        self.status = (len(report) << 22) | (3 << 16) | 2 | int(success)
        self.put(RXSR, self.status)
        self.m.uc.mem_write(RX0, report)
        self.m.call("irq")
        assert self.read32(RXSR) == 2  # DONE acknowledged
        self.put(RXSR, 0)
        self.put(EPIF, 0)


@pytest.fixture
def bulk(bulk_build, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(bench, "Machine", lambda variant, build_dir: Machine("bulk", build_dir=build_dir))
        controller = BulkController(bulk_build[0])
    controller.initialize()
    return controller


def test_bulk_enumeration_and_initial_arms(bulk):
    assert get_descriptor(bulk, 1, 18) == bulk.identity[:12] + b"\x01\x06" + bulk.identity[14:]
    assert bulk.identity[2:4] == b"\x00\x02"
    config = bulk.config[:2] + struct.pack("<HB", 57, 2) + bulk.config[5:] + VENDOR
    for size in (9, 57, 255):
        assert get_descriptor(bulk, 2, size) == config[:size]
    assert get_descriptor(bulk, 0x21, 9) == config[18:27]
    assert get_descriptor(bulk, 0x22, 34).endswith(bytes.fromhex("96 00 08 b1 02 c0"))
    assert struct.unpack("<5I", bulk.m.uc.mem_read(EPCFG, 20)) == (
        0x02000010, 0x02000000, 0x020000F2, 0x020000E2, 0x020008C3)
    assert bulk.read32(EPIE) == 0x000D0005
    assert not bulk.read32(RXCR3) & 8
    assert bulk.setup() == []


def control(device, op, count, crc=0):
    args = c.EP0_BENCH_MAGIC + struct.pack("<BII", op, 42, count)
    if not op:
        args += struct.pack("<I", crc)
    reply = device.interrupt(p.build_realtime(c.RT_EP0_BENCH, args))[-1]
    assert reply[3] == 36 and reply[6:8] == bytes([0, op]) and p.a5_checksum_ok(reply)
    return struct.unpack_from("<III", reply, 20)


def packet(seq, cookie=42, sub=c.RT_BULK_DATA):
    data = c.EP0_BENCH_MAGIC + struct.pack("<II", cookie, seq) + bytes(c.EP0_BENCH_PAYLOAD)
    return p.build_realtime(sub, data)


def test_hid_packet_uses_stock_queue_when_ep3_flag_is_also_set(bulk):
    m = bulk.m
    control(bulk, 8, 1)
    # Stop at the RTOS enqueue call after the stock EP2 handler drains RXBUF.
    enqueue = {"factory_20260906_2318": 0x3347C, "cloud_20260906_2047": 0x332C0,
               "beta_20261111_0021": 0x33BBC}[m.meta["target"]]
    m.stubs[enqueue] = lambda: 0
    hid = p.build_realtime(c.RT_HELLO)
    m.uc.mem_write(RX0, hid)
    bulk.put(EPIF, (1 << 18) | (1 << 19))
    bulk.status = (64 << 22) | (2 << 16) | 3
    bulk.put(RXSR, bulk.status)
    m.call("irq")
    fn, _, ptr, size, _ = m.call_args[-1]
    assert fn == enqueue and size == len(hid) and bytes(m.uc.mem_read(ptr, size)) == hid
    assert bulk.read32(RXCR2) == bulk.read32(RXCR3) == 8
    bulk.send_bulk(packet(0))
    crc = zlib.crc32(packet(0))
    assert control(bulk, 0, 1, crc) == (1, 0, crc)


def test_bulk_arm_fifo_order_retry_and_final_packet(bulk):
    m = bulk.m
    writes, reads = [], []
    m.uc.hook_add(UC_HOOK_MEM_WRITE, lambda uc, op, addr, n, value, _: writes.append((addr, value)),
                  begin=RXCR3, end=RXSR + 3)
    m.uc.hook_add(UC_HOOK_MEM_READ, lambda uc, op, addr, *args: reads.append((addr, len(writes))),
                  begin=RX0, end=RX0 + 63)
    arm = [(RXCR3, 4), (RXCR3, 8)]
    ack = [(RXSR, 2)]
    bulk.send_bulk(packet(0))
    assert writes == ack + [(RXCR3, 0)] and not reads
    writes.clear()
    mask = m.uc.reg_read(UC_ARM_REG_PRIMASK)
    assert control(bulk, 8, 2) == (0, 0, 0)
    assert m.uc.reg_read(UC_ARM_REG_PRIMASK) == mask and writes == arm
    head = m.state().head
    writes.clear()
    bulk.send_bulk(packet(0), success=False)  # failed bus transfer, no data to consume
    assert not reads and writes == ack + arm
    crc = 0
    for seq in range(2):
        writes.clear()
        reads.clear()
        report = packet(seq)
        bulk.send_bulk(report)
        crc = zlib.crc32(report, crc)
        assert reads == [(RX0 + offset, 0) for offset in range(0, 64, 4)]
        if seq == 0:
            assert writes == ack + arm
        else:
            assert writes[:1] == ack and set(writes[1:]) == {(RXCR3, 0)}
    reads.clear()
    bulk.send_bulk(packet(2))  # queued completion after automatic close
    assert not reads and not bulk.read32(RXCR3) & 8
    assert m.state().head == head and not m.decode_calls
    assert control(bulk, 0, 2, crc) == (2, 0, crc)
    assert bulk.read32(RXCR2) == 8


@pytest.mark.parametrize("fault", ["short", "seq", "cookie", "sub", "reset", "configure", "timeout", "stop"])
def test_bulk_error_and_shutdown_preserve_completed_prefix(bulk, fault):
    control(bulk, 8, 64)
    bulk.send_bulk(packet(0))
    assert bulk.read32(RXCR3) == 8
    crc = zlib.crc32(packet(0))
    if fault == "timeout":
        bulk.m.advance(3001)
    elif fault in ("reset", "configure"):
        bulk.event(8 if fault == "reset" else 1)
    elif fault == "stop":
        assert control(bulk, 0, 64, crc) == (1, 0, crc)
    else:
        report = {"short": packet(1)[:-1], "seq": packet(0), "cookie": packet(1, cookie=43),
                  "sub": packet(1, sub=c.RT_EP0_DATA)}[fault]
        bulk.send_bulk(report)
    assert not bulk.read32(RXCR3) & 8
    bulk.send_bulk(packet(1))
    bad = int(fault in ("short", "seq", "cookie", "sub"))
    assert control(bulk, 0, 64, crc) == (1, bad, crc)
    assert not bulk.m.decode_calls and not bulk.m.state().confirmed
    assert control(bulk, 8, 1) == (0, 0, 0)
    assert bulk.read32(RXCR3) == 8


@pytest.mark.parametrize("mode,valid", [(8, True), (8, False), (1, True)])
def test_only_a_verified_bulk_session_confirms_trial(bulk, mode, valid):
    m = bulk.m
    m.gui()
    m.set("gui_ticks", 1000)
    m.advance(61000)
    assert not m.state().confirmed
    control(bulk, mode, 64)
    crc = 0
    for seq in range(64):
        report = packet(seq, sub=c.RT_BULK_DATA if mode == 8 else c.RT_EP0_DATA)
        if mode == 8:
            bulk.send_bulk(report)
        else:
            assert not bulk.read32(RXCR3) & 8
            bulk.send(report)
        crc = zlib.crc32(report, crc)
    assert not m.state().confirmed and not bulk.read32(RXCR3) & 8
    assert control(bulk, 0, 64, crc ^ int(not valid)) == (64, 0, crc)
    m.gui()
    expected = int(mode == 8 and valid)
    assert m.state().confirmed == expected and m.calls.count(m.addrs["FN_TRIAL_CONFIRM"]) == expected
