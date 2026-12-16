"""Exercise the lab and wide firmware IRQs and benchmark CLI against simulated MMIO."""
import os
from pathlib import Path
import struct
import zlib

import pytest
from unicorn import UC_HOOK_MEM_READ

import test_ep0_bench as bench
from emulator import BUILD, Machine
import make_patch
from hwtest.bench_ep0 import Options, run_benchmark
from neos75screen import constants as c, protocol as p
from test_hid_ep0 import (ARM_OUT, RX0, RXCR0, TX0, TXCR0, TXLEN0, ZERO_LENGTH_IN,
                          descriptor)

SET_OUTPUT = bytes.fromhex("21 09 00 02 00 00 40 00")


@pytest.fixture(scope="module", params=["lab", "wide"])
def lab(request, tmp_path_factory):
    source = Path(os.getenv("NEOS75_USB_BUILD") or BUILD) / "neos75_rt_release.bin"
    snapshot = source.read_bytes().ljust(make_patch.APP_SIZE, b"\xff")
    target, stock, _ = make_patch.unpatch_to_stock(snapshot)
    directory = tmp_path_factory.mktemp(request.param)
    image, meta = make_patch.build(stock, request.param, directory)
    assert meta["variant"] == request.param
    return directory, target, stock, image, meta


def test_lab_build_is_pinned_and_restorable(lab):
    _, target, stock, image, meta = lab
    assert (len(image), meta["sha256"]) == make_patch.ep0_fingerprint(stock, meta["variant"])
    snapshot = image.ljust(make_patch.APP_SIZE, b"\xff")
    assert make_patch.ep0_variant(snapshot, target) == meta["variant"]
    assert make_patch.unpatch_to_stock(snapshot) == (target, stock, "patched")


@pytest.fixture
def device(lab, monkeypatch):
    # Reuse the original IRQ entry, FIFO and write-one-to-clear register model.
    with monkeypatch.context() as patch:
        build = lab[-1]["variant"]
        patch.setattr(bench, "Machine", lambda variant, build_dir: Machine(build, build_dir=build_dir))
        controller = bench.Controller(lab[0])
    controller.wide = build == "wide"
    controller.blocks = 32 if controller.wide else 16
    controller.feature = struct.pack("<BBHHH", 0x21, 9, 0x300, 0, controller.blocks * 64)
    return controller


def get_descriptor(device, kind, length):
    packet = struct.pack("<BBHHH", 0x81 if kind >= 0x21 else 0x80, 6, kind << 8, 0, length)
    assert device.setup(packet)[-2:] == ARM_OUT
    data = bytes(device.m.uc.mem_read(TX0, device.read32(TXLEN0)))
    assert device.out(b"") == []  # status OUT belongs to the stock control read
    return data


def assert_stall(writes):
    assert [(addr, value & 1) for addr, value in writes] == [(TXCR0, 1), (RXCR0, 1)]


def test_lab_enumeration_and_idle_feature_stall(device):
    # Read the original descriptors before taking the hooked IRQ path.
    m = device.m
    identity = descriptor(m, 1, 18)
    original = descriptor(m, 0x22, 34)
    config = descriptor(m, 2, 41)
    assert get_descriptor(device, 1, 18) == identity
    assert get_descriptor(device, 2, 255) == config
    assert get_descriptor(device, 0x21, 9) == config[18:27]
    assert config[24:27] == bytes.fromhex("22 22 00")
    # Output inherits logical range 0..255 and count 64. The new unnumbered
    # Feature inherits size 8 and uses a two-byte Report Count.
    report = (original[:22] + bytes.fromhex("75 08 91 02 09 04 96")
              + struct.pack("<H", device.blocks * 64) + bytes.fromhex("b1 02 c0"))
    for length in (9, 34, 255):
        assert get_descriptor(device, 0x22, length) == report[:length]
    assert get_descriptor(device, 2, 41) == config
    assert device.setup(SET_OUTPUT) == []
    assert_stall(device.setup(device.feature))


@pytest.mark.parametrize("mode", ["output", "early", "feature", "feature-late", "dual", "ep2", "feature-dual"])
def test_lab_modes_and_fifo_order(device, mode):
    options = Options(mode=mode)
    blocks = device.blocks if mode.startswith("feature") else 1
    # count=1 keeps the dual test serial. Unicorn has a single CPU context.
    if mode.endswith("dual"):
        counts = [1]
    elif mode == "ep2":
        counts = [1, c.LAB_SIDE_WINDOW + 1]
    else:
        counts = [1, blocks * 2 if blocks > 1 else 4]
    early, crc_reads, fifo_reads = [], [], []
    m = device.m
    table = m.symbols["crc_table"]
    m.uc.hook_add(UC_HOOK_MEM_READ, lambda *args: crc_reads.append(len(device.writes)),
                  begin=table, end=table + 1023)
    m.uc.hook_add(UC_HOOK_MEM_READ, lambda uc, op, addr, *args: fifo_reads.append((addr, len(device.writes))),
                  begin=RX0, end=RX0 + 63)

    def send(report):
        assert mode != "ep2"
        assert len(report) == blocks * 64
        assert device.setup(device.feature if blocks > 1 else SET_OUTPUT) == ARM_OUT
        for i in range(blocks):
            crc_reads.clear()
            fifo_reads.clear()
            expected = ARM_OUT if i + 1 < blocks else ZERO_LENGTH_IN
            assert device.out(report[i * 64:(i + 1) * 64]) == expected
            # No rearm or status write before draining the 16 FIFO words.
            assert fifo_reads == [(RX0 + j, 0) for j in range(0, 64, 4)]
            assert len(crc_reads) == 64
            assert len(set(crc_reads)) == 1 and crc_reads[0] in (0, len(expected))
            early.append(bool(crc_reads[0]))

    result = run_benchmark(device.transport, send, counts, options=options, feature_bytes=device.blocks * 64)
    if mode == "feature-dual" and not device.wide:
        assert not result["ok"] and not early
        return
    assert result["ok"], result
    assert result["flags2"] == (0x1ff if device.wide else 0xff)
    if blocks > 1:
        # A probe and up to two full reports. Always finish CRC before status IN.
        per_report = [mode != "feature-late"] * (blocks - 1) + [False]
        assert early == per_report * (1 if mode == "feature-dual" else 3)
    elif mode == "ep2":
        assert not early
    elif mode == "early":
        assert early == [False, True, True, True, False]
    else:
        assert early == [False] * sum(counts)
    for row in result["rounds"]:
        assert row["seen"] == (0 if mode == "ep2" else row["count"])
        if mode in ("dual", "feature-dual", "ep2"):
            assert row["side_seen"] == (1 if mode == "feature-dual" else row["count"])
            assert not row["side_bad"]
            assert row["side_crc32"] == row["expected_side_crc32"]
    assert not m.state().overflow_count and not m.decode_calls


def test_inconsistent_feature_size_never_starts_a_measurement(device):
    def unexpected_send(report):
        pytest.fail("sent a Feature before confirming the OS and HELLO sizes matched")

    stale_size = 1024 if device.wide else 2048
    result = run_benchmark(device.transport, unexpected_send, [1], options=Options(mode="feature"),
                           feature_bytes=stale_size)
    assert not result["ok"] and not result["rounds"]
    assert_stall(device.setup(device.feature))


def test_corrupt_interrupt_report_is_not_counted(device):
    cookie, count = 42, 2
    args = c.EP0_BENCH_MAGIC + struct.pack("<BII", 5, cookie, count)
    assert device.interrupt(p.build_realtime(c.RT_EP0_BENCH, args))[-1][6] == 0
    data = c.EP0_BENCH_MAGIC + struct.pack("<II", cookie, 0) + bytes(c.EP0_BENCH_PAYLOAD)
    side = bytearray(p.build_realtime(c.RT_LAB_SIDE, data))
    side[-1] ^= 1
    head = device.m.state().head
    device.interrupt(bytes(side))
    # The original GUI path drops a bad checksum before the benchmark handler.
    # The wide producer checks it directly and reports the failure on STOP.
    assert device.m.state().head == head + int(not device.wide)
    stop = c.EP0_BENCH_MAGIC + struct.pack("<BIII", 0, cookie, count, 0)
    reply = device.interrupt(p.build_realtime(c.RT_EP0_BENCH, stop))[-1]
    assert reply[6] == 0
    assert struct.unpack_from("<III", reply, 40) == (0, int(device.wide), 0)


def test_interleaved_feature_dual_and_interrupt_ingress(device):
    # Deliberately exceed the GUI ring capacity without running a GUI tick.
    cookie, count = 4242, 96
    start = c.EP0_BENCH_MAGIC + struct.pack("<BII", 7, cookie, count)
    reply = device.interrupt(p.build_realtime(c.RT_EP0_BENCH, start))[-1]
    if not device.wide:
        assert reply[6] == 0xee
        return
    assert reply[6] == 0
    m = device.m
    head = m.state().head
    crc = side_crc = 0
    for seq in range(count):
        if seq % device.blocks == 0:
            assert device.setup(device.feature) == ARM_OUT
        data = c.EP0_BENCH_MAGIC + struct.pack("<II", cookie, seq) + bytes(c.EP0_BENCH_PAYLOAD)
        control = p.build_realtime(c.RT_EP0_DATA, data)
        end = (seq + 1) % device.blocks == 0
        assert device.out(control) == (ZERO_LENGTH_IN if end else ARM_OUT)
        crc = zlib.crc32(control, crc)
        side = p.build_realtime(c.RT_LAB_SIDE, data)
        # The last side packet arrives after EP0 has finished. On the November
        # target exercise both HID producer entry points, including the A5 path.
        if "FN_A5_ROUTE" in m.addrs and seq % 2:
            m.uc.mem_write(0x2000e000, side)
            # Machine.call sets SP to 0x2000f000. AAPCS passes args 5–7 there.
            m.uc.mem_write(0x2000f000, struct.pack("<III", len(side), 0, 0))
            assert m.call("rt_usb_a5", 0, 0, 0, 0x2000e000) == 0
        else:
            m.hid(side)
        side_crc = zlib.crc32(side, side_crc)
    assert m.state().head == head and not m.state().overflow_count
    stop = c.EP0_BENCH_MAGIC + struct.pack("<BIII", 0, cookie, count, crc)
    reply = device.interrupt(p.build_realtime(c.RT_EP0_BENCH, stop))[-1]
    assert reply[6] == 0 and m.state().head == head + 1
    assert struct.unpack_from("<III", reply, 20) == (count, 0, crc)
    assert struct.unpack_from("<III", reply, 40) == (count, 0, side_crc)
    assert_stall(device.setup(device.feature))


@pytest.mark.parametrize("action", ["restart", "new-setup", "short", "sequence", "length"])
def test_partial_feature_does_not_commit_or_replace_previous_crc(device, action):
    blocks = device.blocks
    cookie, count = 42, blocks * 2
    args = c.EP0_BENCH_MAGIC + struct.pack("<BII", 3, cookie, count)
    assert device.interrupt(p.build_realtime(c.RT_EP0_BENCH, args))[-1][6] == 0
    reports = [p.build_realtime(c.RT_EP0_DATA, c.EP0_BENCH_MAGIC + struct.pack("<II", cookie, i)
                                + bytes(c.EP0_BENCH_PAYLOAD)) for i in range(count)]
    assert device.setup(device.feature) == ARM_OUT
    for i in range(blocks):
        assert device.out(reports[i]) == (ARM_OUT if i + 1 < blocks else ZERO_LENGTH_IN)
    assert device.setup(device.feature) == ARM_OUT
    middle = blocks + blocks // 2
    for i in range(blocks, middle):
        assert device.out(reports[i]) == ARM_OUT
    if action == "restart":
        # A repeated SETUP cancels the first half of this report.
        assert device.setup(device.feature) == ARM_OUT
        for i in range(blocks, count):
            assert device.out(reports[i]) == (ARM_OUT if i + 1 < count else ZERO_LENGTH_IN)
    elif action == "new-setup":
        assert get_descriptor(device, 1, 18)[0:2] == b"\x12\x01"
    elif action == "length":
        # A host with the other firmware's cached Feature size must fail closed.
        wrong_size = 1024 if device.wide else 2048
        assert_stall(device.setup(device.feature[:6] + struct.pack("<H", wrong_size)))
    else:
        assert_stall(device.out(reports[middle][:-1] if action == "short" else reports[middle + 1]))
    expected_count = count if action == "restart" else blocks
    expected_crc = zlib.crc32(b"".join(reports[:expected_count]))
    stop = c.EP0_BENCH_MAGIC + struct.pack("<BIII", 0, cookie, count, expected_crc)
    reply = device.interrupt(p.build_realtime(c.RT_EP0_BENCH, stop))[-1]
    assert reply[6] == 0
    seen, bad, crc = struct.unpack_from("<III", reply, 20)
    assert (seen, crc) == (expected_count, expected_crc)
    assert bad == int(action in ("short", "sequence"))
    assert_stall(device.setup(device.feature))
