"""Run the stock USB initializer and IRQ with a hypothetical second interface.

The synthetic config lives outside the MCU's RAM in Unicorn only. This does
not model USB scheduling, host driver binding or working Bulk transfers.
"""
import struct

import pytest
from unicorn import UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0

from test_hid_ep0 import LAYOUTS, RX0, RXCR0, RXSR, TX0, TXLEN0, descriptor, dispatch_setup, usb

DEVIF, EPIE, EPIF = 0x40009608, 0x40009614, 0x40009624
EPCFG = 0x40009804  # first slot written by the stock endpoint initializer
RXCR2, RXCR3 = RXCR0 + 0x20, RXCR0 + 0x30
VENDOR = bytes.fromhex("09 04 01 00 01 ff 00 00 00 07 05 03 02 40 00 00")


def read32(m, addr):
    return struct.unpack("<I", m.uc.mem_read(addr, 4))[0]


@pytest.fixture
def composite(usb):
    m = usb
    layout = LAYOUTS[m.meta["target"]]
    # init_usb stopped at BL USBD_Init. r0 still points to USBD_Info.
    config_ptr = m.uc.reg_read(UC_ARM_REG_R0) + 8
    original = read32(m, config_ptr)
    config = descriptor(m, 2, 41)
    assert bytes(m.uc.mem_read(original, 41)) == config
    identity = descriptor(m, 1, 18)
    report = descriptor(m, 0x22, 34)

    # Retain HID IF0 / EP2 IN+OUT. IF1 adds only EP3 OUT, leaving replies on HID.
    extended = bytearray(config + VENDOR)
    struct.pack_into("<HB", extended, 2, len(extended), 2)
    scratch = 0x20010000  # dedicated emulator page beyond physical SRAM
    m.uc.mem_map(scratch, 0x1000)
    m.uc.mem_write(scratch, bytes(extended))
    m.uc.mem_write(config_ptr, struct.pack("<I", scratch))

    m.uc.mem_map(0x40000000, 0x1000)  # clock and PHY registers, plain simulated memory
    init, irq = layout.bind - 0x1BE, layout.setup + 0x170
    m.allowed_exec.update(range(init, layout.bind - 0x2A, 2))
    m.allowed_exec.update(range(irq, irq + 0xE4, 2))
    m.symbols.update(usbd_init=init, irq=irq)
    m.call("usbd_init")
    assert bytes(m.uc.mem_read(original, 41)) == config
    return m, bytes(extended), identity, report


def test_stock_enumeration_and_endpoint_setup(composite):
    m, extended, identity, report = composite
    assert len(extended) == 57
    for requested in (9, 57, 255):
        dispatch_setup(m, 0x80, 6, 2 << 8, requested)
        actual = read32(m, TXLEN0)
        assert actual == min(requested, 57)
        assert bytes(m.uc.mem_read(TX0, actual)) == extended[:requested]
    assert descriptor(m, 1, 18) == identity
    assert descriptor(m, 0x22, 34) == report
    # The unmodified descriptor walker configured EP0, HID and the added Bulk
    # endpoint. Packet size, interface, configuration and type are encoded here.
    assert struct.unpack("<5I", m.uc.mem_read(EPCFG, 20)) == (
        0x02000010, 0x02000000, 0x020000F2, 0x020000E2,
        (64 << 19) | (1 << 11) | (1 << 7) | (2 << 5) | 3)
    assert read32(m, EPIE) == 0x000D0005  # IN0/2, OUT0/2/3


def test_stock_set_configuration_only_arms_hid_and_irq_ignores_ep3(composite):
    m = composite[0]
    writes, reads = [], []
    m.uc.hook_add(UC_HOOK_MEM_WRITE, lambda uc, op, addr, n, value, _: writes.append((addr, value)),
                  begin=RX0, end=EPCFG + 0x40)
    m.uc.hook_add(UC_HOOK_MEM_READ, lambda uc, op, addr, *args: reads.append(addr),
                  begin=RX0, end=RX0 + 63)
    # Hardware handles SET_CONFIGURATION and reports DEVIF.SETCFG to the IRQ.
    m.uc.mem_write(DEVIF, struct.pack("<I", 1))
    m.call("irq")
    assert writes == [(DEVIF, 1), (RXCR2, 4), (RXCR2, 8)]
    assert not read32(m, RXCR3) & 8

    # Even if OUT3 completion were raised, the stock IRQ does not service it.
    writes.clear()
    m.uc.mem_write(DEVIF, bytes(4))
    m.uc.mem_write(EPIF, struct.pack("<I", 1 << 19))
    m.uc.mem_write(RXSR, struct.pack("<I", (64 << 22) | (3 << 16) | 3))
    m.call("irq")
    assert not reads  # no FIFO access
    assert not writes  # no DONE acknowledgment or endpoint rearm
