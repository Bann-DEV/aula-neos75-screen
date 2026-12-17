"""One atomic RAM frame over Feature and interrupt OUT, concurrent or serialized."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import secrets
import struct
import threading
import time
from typing import TYPE_CHECKING
import zlib

from . import constants as c
from . import protocol as p
from .errors import ProtocolError, Timeout

if TYPE_CHECKING:
    from .transport import Transport


@dataclass(frozen=True)
class DualFrame:
    cookie: int
    start: bytes
    features: tuple[bytes, ...]
    sides: tuple[bytes, ...]
    commit: bytes
    abort: bytes
    serialized: bool = False


def build_frame(stream_type: int, stream: bytes, tag: int = 0, *, cookie: int | None = None,
                serialized: bool = False) -> DualFrame:
    """Split a valid realtime stream once, including the header in the CRC."""
    if (stream_type not in c.REALTIME_STREAM_TYPES or not 9 <= len(stream) <= c.V5_REGION_BYTES
            or not 0 <= tag <= c.MAX_HOST_PAGES):
        raise ValueError("invalid dual HID frame")
    if cookie is None:
        cookie = secrets.randbelow(0xffffffff) + 1
    if not 0 < cookie <= 0xffffffff:
        raise ValueError("invalid dual HID cookie")
    # V6 requires a non-empty tail. In serial mode spend just one interrupt
    # slot on it, even for long frames, and carry the rest on fast SET_REPORTs.
    tail = min(c.DUAL_SIDE_PAYLOAD, len(stream) - 1)
    if not serialized:
        # A 2 KiB SET_REPORT takes about 2.8 ms. Use overlapping interrupt
        # slots when doing so saves a whole Feature transfer.
        capacity = c.DUAL_PAYLOAD + 27 * c.DUAL_SIDE_PAYLOAD // 10
        count = (len(stream) + capacity - 1) // capacity
        tail = max(tail, len(stream) - count * c.DUAL_PAYLOAD)
    split = len(stream) - tail
    start = p.build_realtime(c.RT_DUAL_START, struct.pack(
        c.DUAL_START_FORMAT, c.DUAL_START_MAGIC, cookie, len(stream), zlib.crc32(stream), tail, stream_type, tag))
    features = tuple(
        (c.DUAL_FEATURE_MAGIC + struct.pack("<II", cookie, seq)
         + stream[i:min(i + c.DUAL_PAYLOAD, split)]).ljust(c.DUAL_FEATURE_BYTES, b"\0")
        for seq, i in enumerate(range(0, split, c.DUAL_PAYLOAD)))
    sides = tuple(p.build_realtime(c.RT_DUAL_SIDE, struct.pack("<IH", cookie, seq)
                                   + stream[i:i + c.DUAL_SIDE_PAYLOAD])
                  for seq, i in enumerate(range(split, len(stream), c.DUAL_SIDE_PAYLOAD)))
    key = struct.pack("<I", cookie)
    return DualFrame(cookie, start, features, sides, p.build_realtime(c.RT_DUAL_COMMIT, key),
                     p.build_realtime(c.RT_DUAL_ABORT, key), serialized)


def _mark_failure(exc: BaseException, stage: str) -> None:
    """Timestamp the original exception in its writer, before join, ABORT or BA replay."""
    exc.dual_hid_failed_at_ns = time.time_ns()
    exc.dual_hid_stage = stage


def _send_both(t: Transport, frame: DualFrame, on_stage: Callable[[str], None] | None = None) -> None:
    """Always fence the side writer before attempting either COMMIT or ABORT."""
    stop = None if frame.serialized else threading.Event()
    errors: list[BaseException] = []

    def send(name: str, packets: tuple[bytes, ...], write: Callable[[bytes], None]) -> None:
        for index, packet in enumerate(packets, 1):
            if stop is not None and stop.is_set():
                return
            try:
                if on_stage:
                    on_stage(name)
                write(packet)
            except BaseException as exc:
                _mark_failure(exc, f"{name} {index}/{len(packets)}")
                if stop is None:
                    raise
                errors.append(exc)
                stop.set()
                return

    if frame.serialized:
        # Both endpoints share the receive FIFO. Finish the control transfers
        # before submitting any EP2 data, including the very first frame.
        send("EP0 Feature", frame.features, t.write_feature)
        send("EP2 Side", frame.sides, t.write)
        return

    writer = threading.Thread(target=send, args=("EP2 Side", frame.sides, t.write), name="neos75-ep2", daemon=True)
    writer.start()
    try:
        send("EP0 Feature", frame.features, t.write_feature)
    finally:
        writer.join()
    if errors:
        # An I/O failure fences the other writer inside the guard. Preserve
        # the original I/O cause even if the fenced writer reported first.
        raise next((exc for exc in errors if isinstance(exc, OSError)), errors[0])


def tagged(report: bytes) -> bool:
    """Dual frame-done extends the ordinary event with a nonzero frame cookie."""
    return p.is_frame_done(report) and report[3] == 11


def transfer(t: Transport, frame: DualFrame, reply_s: float, frame_s: float, *,
             on_stage: Callable[[str], None] | None = None) -> p.FrameDone:
    """Consume only acknowledgements for this cookie. The reader handles knob events."""
    key = struct.pack("<I", frame.cookie)

    def wait(sub: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        done = sub == c.RT_EVENT_FRAME_DONE
        while (remaining := deadline - time.monotonic()) > 0:
            report = t.read(remaining)
            if report is None:
                break
            if (p.is_realtime_report(report, sub) and p.a5_checksum_ok(report)
                    and report[3] == (11 if done else 7)
                    and (report[11:15] if done else report[7:11]) == key):
                return report
        raise Timeout(f"dual HID reply missing for 0x{sub:02x}")

    with t.dual_session(frame.start, frame.features, frame.sides, frame.commit, frame.abort):
        committed = False
        stage = "EP2 START"
        try:
            if on_stage:
                on_stage(stage)
            t.write(frame.start)
            stage = "START reply"
            if on_stage:
                on_stage(stage)
            status = wait(c.RT_DUAL_START, reply_s)[6]
            if status == c.FRAME_NOT_REALTIME:
                return p.FrameDone(status, 0, 0)
            if status:
                raise ProtocolError(f"dual HID start rejected ({status})")
            stage = "data"
            _send_both(t, frame, on_stage)
            stage = "EP2 COMMIT"
            if on_stage:
                on_stage(stage)
            t.write(frame.commit)
            committed = True
            stage = "FRAME_DONE reply"
            if on_stage:
                on_stage(stage)
            result = p.parse_frame_done(wait(c.RT_EVENT_FRAME_DONE, frame_s))
            if result.status in (c.FRAME_TOO_LARGE, c.FRAME_DROPPED_BUSY):
                raise ProtocolError(f"dual HID reassembly failed ({result.status})")
            return result
        except BaseException as exc:
            # Keep the writer's more specific packet number and the native exception (including winerror).
            if stage != "data" or not hasattr(exc, "dual_hid_stage"):
                _mark_failure(exc, stage)
            # Only a completed request or an acknowledged cancellation leaves
            # the receiver ready for a new dual START on this handle.
            exc.dual_hid_retry_ready = committed and isinstance(exc, ProtocolError)
            if not committed and t.lost is None:
                try:
                    t.write(frame.abort)
                    exc.dual_hid_retry_ready = wait(c.RT_DUAL_ABORT, reply_s)[6] == 0
                except Exception:
                    # A new realtime BA start also invalidates any uncommitted dual frame.
                    pass
            raise
