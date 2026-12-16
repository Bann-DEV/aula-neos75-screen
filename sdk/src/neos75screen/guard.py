"""Allow-list applied to every outgoing report before it can reach the device.

Allowed:
- A5 `41` queries of the known kinds, `39` with data 01/02/A1/A2, `38` time sync, `3B` realtime requests;
- 11-class `11 01` / `11 02` with a valid CRC;
- dual-HID RAM frames only in a prevalidated session, with ordered Feature and EP2 data;
- BA packets only inside a stream session opened by the SDK: the first packet must be type 5A or 5B
  (B0 or FC only when the session was opened with persistent=True), followed by exactly the announced
  number of data bytes, in data packets that cannot be mistaken for a stream start.

Everything else (`34 xx`, `13 xx`, `FE`, other A5 commands, unknown BA types, ...) raises ForbiddenPacket.
"""
from __future__ import annotations

import struct
import threading
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from . import constants as c
from . import protocol as p
from .errors import ForbiddenPacket


@dataclass
class _Stream:
    persistent: bool
    started: bool = False
    length: int = 0
    received: int = 0


@dataclass
class _Ep0Bench:
    cookie: int
    limit: int
    crc32: int
    mode: int = 1
    wide: bool = False
    side: int = 0
    drained: int = 0
    started: bool = False
    stopped: bool = False
    seq: int = 0


@dataclass
class _DualFrame:
    start: bytes
    features: tuple[bytes, ...]
    sides: tuple[bytes, ...]
    commit: bytes
    abort: bytes
    started: bool = False
    ended: bool = False
    failed: bool = False
    feature: int = 0
    side: int = 0

    def validate(self) -> None:
        """Prove both immutable packet sequences encode exactly the declared RAM image."""
        if (type(self.features) is not tuple or type(self.sides) is not tuple
                or any(type(r) is not bytes or len(r) != c.REPORT_SIZE
                       for r in (self.start, self.commit, self.abort))):
            raise ForbiddenPacket("invalid dual HID frame")
        fields = struct.unpack_from(c.DUAL_START_FORMAT, self.start, c.RT_FIELDS_OFFSET)
        magic, cookie, total, expected_crc, tail, stream_type, tag = fields
        if (magic != c.DUAL_START_MAGIC or not cookie or not 0 < tail < total <= c.V5_REGION_BYTES
                or stream_type not in c.REALTIME_STREAM_TYPES or tag > c.MAX_HOST_PAGES
                or self.start != p.build_realtime(c.RT_DUAL_START, struct.pack(c.DUAL_START_FORMAT, *fields))
                or self.commit != p.build_realtime(c.RT_DUAL_COMMIT, struct.pack("<I", cookie))
                or self.abort != p.build_realtime(c.RT_DUAL_ABORT, struct.pack("<I", cookie))):
            raise ForbiddenPacket("invalid dual HID control reports")
        head = total - tail
        if (len(self.features) != (head + c.DUAL_PAYLOAD - 1) // c.DUAL_PAYLOAD
                or len(self.sides) != (tail + c.DUAL_SIDE_PAYLOAD - 1) // c.DUAL_SIDE_PAYLOAD):
            raise ForbiddenPacket("incorrect dual HID packet counts")
        crc = 0
        for seq, packet in enumerate(self.features):
            size = min(head - seq * c.DUAL_PAYLOAD, c.DUAL_PAYLOAD)
            if (type(packet) is not bytes or len(packet) != c.DUAL_FEATURE_BYTES
                    or packet[:12] != c.DUAL_FEATURE_MAGIC + struct.pack("<II", cookie, seq)
                    or any(packet[12 + size:])):
                raise ForbiddenPacket("malformed dual HID Feature report")
            crc = zlib.crc32(packet[12:12 + size], crc)
        for seq, packet in enumerate(self.sides):
            size = min(tail - seq * c.DUAL_SIDE_PAYLOAD, c.DUAL_SIDE_PAYLOAD)
            if type(packet) is not bytes or len(packet) != c.REPORT_SIZE:
                raise ForbiddenPacket("invalid dual HID side report")
            body = packet[12:12 + size]
            if packet != p.build_realtime(c.RT_DUAL_SIDE, struct.pack("<IH", cookie, seq) + body):
                raise ForbiddenPacket("malformed dual HID side report")
            crc = zlib.crc32(body, crc)
        if crc != expected_crc:
            raise ForbiddenPacket("dual HID image CRC32 mismatch")

    def check(self, packet: bytes, feature: bool) -> None:
        if self.ended or type(packet) is not bytes:
            raise ForbiddenPacket("invalid or finished dual HID frame")
        if feature:
            if (not self.started or self.failed or self.feature >= len(self.features)
                    or packet != self.features[self.feature]):
                raise ForbiddenPacket("unexpected dual HID Feature report")
            self.feature += 1
        elif not self.started and packet == self.start:
            self.started = True
        elif self.started and packet == self.abort:
            self.ended = True
        elif not self.started or self.failed:
            raise ForbiddenPacket("dual HID frame not ready")
        elif self.side < len(self.sides) and packet == self.sides[self.side]:
            self.side += 1
        elif packet == self.commit and self.feature == len(self.features) and self.side == len(self.sides):
            self.ended = True
        else:
            raise ForbiddenPacket("unexpected dual HID interrupt report")


_ZEROS = bytes(c.REPORT_SIZE)


def _require_zero(report: bytes, start: int, what: str) -> None:
    if start < len(report) and report[start:] != _ZEROS[:len(report) - start]:
        raise ForbiddenPacket(f"{what}: non-zero bytes after offset {start}")


class PacketGuard:
    """Validates reports and tracks the BA stream the SDK has opened."""

    def __init__(self) -> None:
        self._stream: _Stream | None = None
        self._bench: _Ep0Bench | None = None
        self._dual: _DualFrame | None = None
        self._lock = threading.Lock()

    def _require_idle(self) -> None:
        if self._stream is not None or self._bench is not None or self._dual is not None:
            raise ForbiddenPacket("a stream is already in progress")

    def open_stream(self, persistent: bool) -> None:
        with self._lock:
            self._require_idle()
            self._stream = _Stream(persistent)

    def close_stream(self) -> None:
        with self._lock:
            self._stream = None

    def open_dual(self, start: bytes, features: tuple[bytes, ...], sides: tuple[bytes, ...],
                  commit: bytes, abort: bytes) -> None:
        with self._lock:
            self._require_idle()
            frame = _DualFrame(start, features, sides, commit, abort)
            frame.validate()
            self._dual = frame

    def close_dual(self) -> None:
        with self._lock:
            self._dual = None

    def dual_write_failed(self, packet: bytes) -> None:
        """Permit only ABORT after an I/O failure, including a failed COMMIT."""
        with self._lock:
            if self._dual is not None:
                self._dual.failed = True
                self._dual.ended = packet == self._dual.abort

    def check_feature(self, report: bytes) -> None:
        with self._lock:
            if self._dual is None:
                raise ForbiddenPacket("Feature report outside a dual HID frame")
            self._dual.check(report, True)

    @contextmanager
    def ep0_benchmark(self, cookie: int, limit: int, crc32: int, *, mode: int = 1,
                      wide: bool = False, bulk: bool = False) -> Iterator[None]:
        """Opt in for one start, bounded ordered SET_REPORTs and a matching (possibly early) stop."""
        if (type(cookie) is not int or not 1 <= cookie <= 0xFFFFFFFF
                or type(limit) is not int or not 1 <= limit <= c.EP0_BENCH_MAX
                or type(crc32) is not int or not 0 <= crc32 <= 0xFFFFFFFF
                or type(wide) is not bool or type(mode) is not int or type(bulk) is not bool
                or not 1 <= mode <= (8 if wide else 6) or bulk != (mode == 8)
                or (mode in (3, 6, 7) and limit % (c.WIDE_FEATURE_BLOCKS if wide else c.LAB_FEATURE_BLOCKS))):
            raise ForbiddenPacket("invalid EP0 benchmark session")
        with self._lock:
            self._require_idle()
            self._bench = _Ep0Bench(cookie, limit, crc32, mode, wide)
        try:
            yield
        finally:
            with self._lock:
                self._bench = None

    def _check_benchmark(self, report: bytes, ep0: bool, bulk: bool) -> None:
        b = self._bench
        if b is None or b.stopped:
            raise ForbiddenPacket("no active EP0 benchmark session")
        # Compare the entire canonical frame, including checksum and control padding.
        if ep0 or bulk:
            if (ep0 and bulk) or bulk != (b.mode == 8):
                raise ForbiddenPacket("wrong benchmark endpoint")
            body = c.EP0_BENCH_MAGIC + struct.pack("<II", b.cookie, b.seq) + report[-c.EP0_BENCH_PAYLOAD - 1:-1]
            sub = c.RT_BULK_DATA if bulk else c.RT_EP0_DATA
            if not b.started or b.mode == 5 or b.seq >= b.limit or report != p.build_realtime(sub, body):
                raise ForbiddenPacket("invalid benchmark data")
            b.seq += 1
        elif b.started and b.mode in (4, 5, 7) and report[5] == c.RT_LAB_SIDE:
            body = c.EP0_BENCH_MAGIC + struct.pack("<II", b.cookie, b.side) + report[-c.EP0_BENCH_PAYLOAD - 1:-1]
            if (b.side >= b.limit or (not b.wide and b.side - b.drained >= c.LAB_SIDE_WINDOW)
                    or report != p.build_realtime(c.RT_LAB_SIDE, body)):
                raise ForbiddenPacket("invalid interrupt benchmark data")
            b.side += 1
        elif (b.started and not b.wide and b.mode in (4, 5) and b.side - b.drained == c.LAB_SIDE_WINDOW
              and report == p.build_realtime(c.RT_HELLO)):
            b.drained = b.side
        else:
            body = c.EP0_BENCH_MAGIC + struct.pack("<BII", 0 if b.started else b.mode, b.cookie, b.limit)
            if b.started:
                body += struct.pack("<I", b.crc32)
            if report != p.build_realtime(c.RT_EP0_BENCH, body):
                raise ForbiddenPacket("invalid EP0 benchmark control")
            if b.started:
                b.stopped = True
            else:
                b.started = True

    def check(self, report: bytes, *, ep0: bool = False, bulk: bool = False) -> None:
        """Raise ForbiddenPacket unless the 64-byte report is allowed; update the stream state if it is."""
        with self._lock:
            self._check(report, ep0, bulk)

    def _check(self, report: bytes, ep0: bool, bulk: bool) -> None:
        if len(report) != c.REPORT_SIZE:
            raise ForbiddenPacket(f"report must be {c.REPORT_SIZE} bytes, got {len(report)}")
        if ep0 or bulk or self._bench is not None:
            self._check_benchmark(report, ep0, bulk)
            return
        if self._dual is not None:
            self._dual.check(report, False)
            return
        head = report[0]
        if head == c.A5:
            self._check_a5(report)
        elif head == c.CLASS11:
            self._check_class11(report)
        elif head == c.BA:
            self._check_ba(report)
        else:
            raise ForbiddenPacket(f"report class 0x{head:02X} is not allowed")

    @staticmethod
    def _check_a5(report: bytes) -> None:
        length = p.a5_frame_length(report)
        if length is None or not p.a5_checksum_ok(report):
            raise ForbiddenPacket("malformed A5 frame")
        _require_zero(report, length, "A5 frame")
        cmd, index, data = report[1], report[4], report[c.A5_DATA_OFFSET:length - 1]
        if report[2] != 0:
            raise ForbiddenPacket("A5 byte 2 must be zero")
        if cmd == c.CMD_QUERY:
            if data or index not in c.QUERY_KINDS:
                raise ForbiddenPacket(f"A5 41 kind 0x{index:02X} is not allowed")
            return
        if index != 0:
            raise ForbiddenPacket("A5 byte 4 must be zero")
        if cmd == c.CMD_CONTROL:
            if len(data) != 1 or data[0] not in c.CONTROL_CODES:
                raise ForbiddenPacket(f"A5 39 data {data.hex()} is not allowed")
        elif cmd == c.CMD_TIME_SYNC:
            if len(data) != c.TIME_SYNC_DATA_LEN or data[0] != c.TIME_SYNC_MARKER:
                raise ForbiddenPacket("malformed A5 38 time sync")
        elif cmd == c.CMD_REALTIME:
            injection = len(data) == 2 and data[0] == c.RT_INJECT_KNOB and data[1] in (c.KNOB_NEXT, c.KNOB_PREVIOUS)
            btn_inject = (len(data) == 3 and data[0] == c.RT_INJECT_BUTTON
                          and data[1] <= c.MAX_BUTTON_KEY_ID and data[2] in c.BUTTON_INJECT_STATES)
            pages = len(data) == 2 and data[0] == c.RT_SET_PAGES and 1 <= data[1] <= c.MAX_HOST_PAGES
            takeover = len(data) == 2 and data[0] == c.RT_KNOB_TAKEOVER and data[1] in (0, 1)
            backlight = (len(data) == 2 and data[0] == c.RT_BACKLIGHT
                         and (data[1] <= 100 or data[1] == c.BACKLIGHT_RESTORE))
            if (not injection and not btn_inject and not pages and not takeover and not backlight
                    and (len(data) != 1 or data[0] not in c.RT_REQUESTS)):
                raise ForbiddenPacket(f"A5 3B request {data.hex()} is not allowed")
        else:
            raise ForbiddenPacket(f"A5 command 0x{cmd:02X} is not allowed")

    @staticmethod
    def _check_class11(report: bytes) -> None:
        if report[1] not in c.CLASS11_SUBS:
            raise ForbiddenPacket(f"11-class sub 0x{report[1]:02X} is not allowed")
        _require_zero(report[:c.CLASS11_CRC_OFFSET], 2, "11-class report")
        _require_zero(report, c.CLASS11_CRC_OFFSET + 2, "11-class report")
        if not p.class_report_crc_ok(report):
            raise ForbiddenPacket("11-class report has a bad CRC")

    def _check_ba(self, report: bytes) -> None:
        stream = self._stream
        if stream is None:
            raise ForbiddenPacket("BA packet outside an SDK stream")
        if not stream.started:
            start = p.parse_ba_start(report)
            if start is None:
                raise ForbiddenPacket("first BA packet must be a stream start")
            stream_type, length = start
            if stream_type in c.PERSISTENT_STREAM_TYPES and not stream.persistent:
                raise ForbiddenPacket(f"BA type {stream_type:02X} (flash media) requires persistent=True")
            if stream_type not in c.REALTIME_STREAM_TYPES and stream_type not in c.PERSISTENT_STREAM_TYPES:
                raise ForbiddenPacket(f"BA stream type 0x{stream_type:02X} is not allowed")
            if length == 0:
                raise ForbiddenPacket("empty BA stream")
            tag = report[c.BA_START_TAG_OFFSET]
            if tag and (stream_type not in c.REALTIME_STREAM_TYPES or tag > c.MAX_HOST_PAGES):
                raise ForbiddenPacket(f"BA start page tag {tag} is not allowed")
            _require_zero(report, c.BA_START_TAG_OFFSET + 1, "BA start")
            stream.started, stream.length = True, length
            return
        if p.looks_like_ba_start(report):
            raise ForbiddenPacket("BA data packet would be read as a stream start")
        n = report[1]
        if not 1 <= n <= c.BA_CHUNK or n > stream.length - stream.received:
            raise ForbiddenPacket(f"BA data length {n} is invalid at {stream.received}/{stream.length}")
        block_end = (stream.received + n) % c.BA_BLOCK == 0
        _require_zero(report, 2 + n + (c.BA_CRC_SIZE if block_end else 0), "BA data")
        stream.received += n
