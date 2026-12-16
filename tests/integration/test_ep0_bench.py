"""Real benchmark CLI protocol against compiled EP0 IRQ branches, with synthetic MMIO."""
import os
from pathlib import Path
import struct
import sys
import zlib

import pytest
from unicorn import UC_HOOK_MEM_READ

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "firmware"), str(ROOT / "firmware" / "tests")]

from emulator import BUILD, Machine
import make_patch
from hwtest.bench_ep0 import run_benchmark
from neos75screen import constants as c, protocol as p
from neos75screen.transport import MockTransport
from test_hid_ep0 import (ARM_OUT, LAYOUTS, RX0, RXSR, SETUP, ZERO_LENGTH_IN,
                          init_usb, watch_control_writes)

DEVIF, EPIF, SETUPSR = 0x40009608, 0x40009624, 0x40009620


@pytest.fixture(scope="module")
def build_dir(tmp_path_factory):
    source = Path(os.getenv("NEOS75_USB_BUILD") or BUILD) / "neos75_rt_release.bin"
    snapshot = source.read_bytes().ljust(make_patch.APP_SIZE, b"\xff")
    target, stock, _ = make_patch.unpatch_to_stock(snapshot)
    directory = tmp_path_factory.mktemp("ep0")
    image, meta = make_patch.build(stock, "ep0", directory)
    assert (len(image), meta["sha256"]) == make_patch.ep0_fingerprint(stock)
    assert make_patch.unpatch_to_stock(image.ljust(make_patch.APP_SIZE, b"\xff")) == (target, stock, "patched")
    return directory


class Controller:
    """The USB driver reads SUCC and length after acknowledging DONE (write one to clear)."""

    def __init__(self, directory):
        self.m = m = init_usb(Machine("ep0", build_dir=directory))
        irq = LAYOUTS[m.meta["target"]].setup + 0x170
        m.symbols["irq"] = irq
        m.allowed_exec.update(range(irq, irq + 0xE4, 2))
        m.uc.hook_add(UC_HOOK_MEM_READ, self.read_status, begin=RXSR, end=SETUPSR + 3)
        self.writes = watch_control_writes(m)
        self.transport = MockTransport(self.interrupt)

    def read_status(self, uc, op, addr, size, value, data):
        if self.read32(addr) == 2:  # first read after W1C
            self.put(addr, self.status)
        else:  # the OUT handler reads length after the IRQ's success check
            assert self.read32(addr) == self.status

    def put(self, addr, value):
        self.m.uc.mem_write(addr, struct.pack("<I", value))

    def read32(self, addr):
        return struct.unpack("<I", self.m.uc.mem_read(addr, 4))[0]

    def interrupt(self, report):
        before = len(self.m.sent)
        self.m.hid(report)
        self.m.gui()
        return self.m.sent[before:]

    def setup(self, packet=bytes.fromhex("21 09 00 02 00 00 40 00")):
        self.writes.clear()
        self.m.uc.mem_write(SETUP, packet)
        self.put(DEVIF, 1 << 6)
        self.put(EPIF, 0)
        self.status = 1
        self.m.call("irq")
        return self.writes.copy()

    def out(self, report):
        self.writes.clear()
        self.m.uc.mem_write(RX0, report)
        self.put(DEVIF, 0)
        self.put(EPIF, 1 << 16)
        self.status = (len(report) << 22) | 1
        self.m.call("irq")
        return self.writes.copy()

    def send(self, report):
        assert self.setup() == ARM_OUT
        assert self.out(report) == ZERO_LENGTH_IN


@pytest.fixture
def device(build_dir):
    return Controller(build_dir)


def test_sdk_uses_real_ep0_irq_and_only_confirms_after_verified_run(device):
    m = device.m
    m.gui()
    m.set("gui_ticks", 1000)
    m.advance(61000)
    assert not m.state().confirmed
    result = run_benchmark(device.transport, device.send, [1, 63])
    assert result["ok"], result
    assert not m.state().confirmed
    result = run_benchmark(device.transport, device.send, [64, 257])
    assert result["ok"], result
    assert m.state().confirmed and m.calls.count(m.addrs["FN_TRIAL_CONFIRM"]) == 1
    assert not m.state().active and not m.state().armed
    assert not m.state().overflow_count and not m.decode_calls
    assert device.setup() == []  # stock callback again


@pytest.mark.parametrize("fault", ["short", "seq", "cookie", "crc", "timeout", "reset"])
def test_failed_transfer_does_not_confirm_or_stay_enabled(device, fault):
    m = device.m
    m.gui()
    cookie, count = 42, 64
    args = c.EP0_BENCH_MAGIC + struct.pack("<BII", 1, cookie, count)
    assert device.interrupt(p.build_realtime(c.RT_EP0_BENCH, args))[-1][6] == 0
    assert device.setup() == ARM_OUT
    if fault == "reset":
        # A new SETUP aborts the pending write. A normal descriptor and its empty
        # status OUT must both still reach the original USB stack.
        assert device.setup(bytes.fromhex("80 06 00 01 00 00 12 00"))[-2:] == ARM_OUT
        assert device.out(b"") == []
    elif fault == "timeout":
        m.advance(3001)
    else:
        crc = 0
        for seq in range(count):
            data = c.EP0_BENCH_MAGIC + struct.pack("<II", cookie + int(fault == "cookie"),
                                                   seq + int(fault == "seq")) + bytes(45)
            report = p.build_realtime(c.RT_EP0_DATA, data)
            if fault != "crc":
                assert device.out(report[:-1] if fault == "short" else report) != ZERO_LENGTH_IN
                break
            if seq:
                assert device.setup() == ARM_OUT
            assert device.out(report) == ZERO_LENGTH_IN
            crc = zlib.crc32(report, crc)
        stop = c.EP0_BENCH_MAGIC + struct.pack("<BIII", 0, cookie, count, crc ^ 1)
        reply = device.interrupt(p.build_realtime(c.RT_EP0_BENCH, stop))[-1]
        assert reply[6] == 0
        assert struct.unpack_from("<II", reply, 20) == ((64, 0) if fault == "crc" else (0, 1))
    assert device.setup() == []
    m.set("gui_ticks", 1000)
    m.advance(61000)
    assert not m.state().confirmed and not m.decode_calls
    assert p.parse_hello(device.interrupt(p.build_realtime(c.RT_HELLO))[-1]).flags2 & c.FLAG2_EP0_BENCH
