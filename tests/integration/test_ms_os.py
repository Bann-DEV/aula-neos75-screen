"""Exercise the composite firmware's control-IN and PnP identity via the real USB IRQ."""
import struct

import pytest

from test_usb_bulk import bulk, bulk_build
from test_hid_ep0 import TX0, TXLEN0, ARM_OUT
from hwtest.bulk_winusb import INTERFACE_GUID
from hwtest.bench_ep0 import Options, run_benchmark

DEVIF, EPIF, TXSR0 = 0x40009608, 0x40009624, 0x40009404


def control_read(device, kind, code, value, index, requested):
    setup = struct.pack("<BBHHH", kind, code, value, index, requested)
    assert device.setup(setup)[-2:] == ARM_OUT
    result = b""
    for _ in range(4):
        n = device.read32(TXLEN0)
        assert 0 < n <= min(64, requested - len(result))
        result += bytes(device.m.uc.mem_read(TX0, n))
        if n < 64 or len(result) == requested:
            break
        device.put(DEVIF, 0)
        device.put(EPIF, 1)
        device.put(TXSR0, 3)
        device.m.call("irq")
    device.out(b"")
    return result


def test_original_serial_with_composite_suffix(bulk):
    for length in (2, 28, 255):
        assert control_read(bulk, 0x80, 6, 0x303, 0x409, length) == (
            bytes([28, 3]) + "123456789ABCB".encode("utf-16le"))[:length]


def test_compatible_id_only_applies_to_vendor_interface(bulk):
    string = control_read(bulk, 0x80, 6, 0x3ee, 0, 18)
    assert string == bytes([18, 3]) + "MSFT100".encode("utf-16le") + b"\x23\0"
    for length in (16, 40, 255):
        data = control_read(bulk, 0xc0, string[16], 0, 4, length)
        assert data == (struct.pack("<IHHB7xBB8s14x", 40, 0x100, 4, 1, 1, 1, b"WINUSB"))[:length]


@pytest.mark.parametrize("length", [10, 146, 255])
def test_winusb_interface_guid_multi_packet(bulk, length):
    expected = (struct.pack("<IHHHIIH", 146, 0x100, 5, 1, 136, 7, 42)
                + "DeviceInterfaceGUIDs\0".encode("utf-16le") + struct.pack("<I", 80)
                + (INTERFACE_GUID + "\0\0").encode("utf-16le"))
    assert control_read(bulk, 0xc1, 0x23, 1, 5, length) == expected[:length]


def test_guarded_bulk_tool_through_composite_irq(bulk):
    sent = []

    def transfer(batch):
        sent.append(len(batch))
        for offset in range(0, len(batch), 64):
            bulk.send_bulk(batch[offset:offset+64])

    result = run_benchmark(bulk.transport, pytest.fail, [1, 65], bulk_send=transfer,
                           options=Options("bulk", "precheck", bulk_blocks=32))
    assert result["ok"] and result["flags2"] == 0x3ff, result
    assert sent == [64, 2048, 2048, 64]
    assert result["rounds"][-1]["seen"] == 65
