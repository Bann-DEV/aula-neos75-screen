"""Windows / macOS 屏幕 USB 测速。暂停显示，先校验单包，再测预制报告，最后恢复显示。

仅限对应的 V5 实验版。Bulk 版须单轮至少 64 块 Bulk 校验成功才能确认试运行。
示例：python -B hwtest/bench_ep0.py --mode feature --counts 1 128 4096 16384
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import dataclass, replace
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import struct
import sys
import threading
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
if __name__ in ("__main__", "__mp_main__"):
    sys.path[:0] = [str(ROOT / "sdk" / "src"), str(ROOT)]

from neos75screen import Neos75Error, Transport, constants as c, protocol as p

DEFAULT_COUNTS = (1, 100, 1000, 5000)
_RESULT = struct.Struct("<BB4s7I")
_SIDE = struct.Struct("<3I")
_MODES = {"output": 1, "early": 2, "feature": 3, "dual": 4, "ep2": 5, "feature-late": 6,
          "feature-dual": 7, "bulk": 8}


@dataclass(frozen=True)
class Options:
    mode: str = "output"
    sender: str = "python"
    depth: int = 1
    wide: bool = False
    bulk_blocks: int = 1024

    @property
    def blocks(self):
        if self.mode in ("feature", "feature-late", "feature-dual"):
            return c.WIDE_FEATURE_BLOCKS if self.wide else c.LAB_FEATURE_BLOCKS
        return 1

    def validate(self):
        if self.mode not in _MODES or self.sender not in ("python", "precheck", "hidd", "ioctl"):
            raise ValueError("未知的测试模式")
        if self.depth not in (1, 2, 4, 8) or (self.depth != 1 and self.sender != "ioctl"):
            raise ValueError("仅 ioctl 支持多请求排队")
        if self.mode == "ep2" and self.sender not in ("python", "precheck"):
            raise ValueError("EP2 仅支持 python 或 precheck 发送")
        if type(self.bulk_blocks) is not int or not 1 <= self.bulk_blocks <= 1024:
            raise ValueError("Bulk 每批需要 1–1024 个 64 字节块")
        if self.mode == "bulk" and self.sender not in ("python", "precheck"):
            raise ValueError("Bulk 仅支持 python 或 precheck 发送")


def _counts(counts: Sequence[int]) -> tuple[int, ...]:
    if not counts or any(type(n) is not int or not 1 <= n <= c.EP0_BENCH_MAX for n in counts):
        raise ValueError(f"每轮报告数须为 1–{c.EP0_BENCH_MAX}")
    return tuple(counts) if counts[0] == 1 else (1, *counts)


def _request(t: Transport, sub: int, args: bytes, timeout_s: float) -> bytes:
    t.write(p.build_realtime(sub, args))
    deadline = time.monotonic() + timeout_s
    while (left := deadline - time.monotonic()) > 0:
        report = t.read(left)
        if report is None:
            break
        if p.is_realtime_report(report, sub):
            if not p.a5_checksum_ok(report) or report[2] or report[4]:
                raise RuntimeError(f"控制回复校验失败，子命令 {sub:02X}")
            return report
    raise TimeoutError(f"等待控制回复超时，子命令 {sub:02X}")


def _control(t: Transport, op: int, cookie: int, count: int, crc: int, timeout_s: float,
             side: bool = False) -> tuple:
    args = c.EP0_BENCH_MAGIC + struct.pack("<BII", op, cookie, count)
    if not op:
        args += struct.pack("<I", crc)
    reply = _request(t, c.RT_EP0_BENCH, args, timeout_s)
    if p.realtime_not_understood(reply):
        raise RuntimeError(f"设备拒绝测速控制，op={op}。请确认屏幕处于空闲状态")
    if reply[c.A5_LEN_OFFSET] != _RESULT.size + 2 + (_SIDE.size if side else 0):
        raise RuntimeError("测速控制回复长度错误")
    rc, action, magic, nonce, limit, *stats = _RESULT.unpack_from(reply, c.RT_FIELDS_OFFSET)
    if rc or (action, magic, nonce, limit) != (op, c.EP0_BENCH_MAGIC, cookie, count):
        raise RuntimeError(f"测速控制回复不匹配或被拒绝，op={op} rc={rc}")
    if side:
        stats.extend(_SIDE.unpack_from(reply, c.RT_FIELDS_OFFSET + _RESULT.size))
    return tuple(stats)


def _measure(t: Transport, send: Callable[[bytes], None], row: dict, timeout_s: float,
             options: Options, native, heartbeat) -> None:
    count, blocks = row["count"], options.blocks
    mode = _MODES[options.mode]
    side = mode in (4, 5, 7)
    cookie = secrets.randbelow(0xFFFFFFFF) + 1

    def generate(sub):
        return [p.build_realtime(sub, c.EP0_BENCH_MAGIC + struct.pack("<II", cookie, i)
                                 + secrets.token_bytes(c.EP0_BENCH_PAYLOAD)) for i in range(count)]

    reports = generate(c.RT_BULK_DATA if mode == 8 else c.RT_EP0_DATA) if mode != 5 else []
    interrupt = generate(c.RT_LAB_SIDE) if side else []
    crc = zlib.crc32(b"".join(reports))
    row.update(expected_crc32=crc, sent=0, blocks_per_call=blocks)
    latency, errors = [], []
    stop = threading.Event()
    side_crc = 0
    sent_side = 0
    bulk_sent = 0

    def interrupt_stream():
        nonlocal sent_side, side_crc
        try:
            for packet in interrupt:
                if stop.is_set():
                    break
                t.write(packet)
                sent_side += 1
                side_crc = zlib.crc32(packet, side_crc)
                if (not options.wide and sent_side % c.LAB_SIDE_WINDOW == 0
                        and sent_side < count and not stop.is_set()):
                    # HELLO in the same FIFO can only reply after preceding writes have drained.
                    hello = p.parse_hello(_request(t, c.RT_HELLO, b"", timeout_s))
                    if not hello or not hello.flags2 & c.FLAG2_EP0_LAB:
                        raise RuntimeError("EP2 分批确认失败")
                if mode == 5:
                    heartbeat()
        except Exception as exc:
            errors.append(exc)
            stop.set()

    # Control messages and EP2 data use Transport.write. Guard every EP0 block,
    # also in Python when the timed loop runs in a compiled helper.
    with t._guard.ep0_benchmark(cookie, count, crc, mode=mode, wide=options.wide, bulk=mode == 8):
        worker = start = None
        try:
            _control(t, mode, cookie, count, crc, timeout_s, side)
            if options.sender != "python":
                for report in reports:
                    if mode == 8:
                        t._guard.check(report, bulk=True)
                    else:
                        t._guard.check(report, ep0=True)
            start = time.perf_counter_ns()
            if mode in (4, 7) and count == blocks:
                interrupt = interrupt[:1]
                interrupt_stream()
            elif mode in (4, 7):
                worker = threading.Thread(target=interrupt_stream)
                worker.start()
            if mode == 5:
                interrupt_stream()
            elif mode == 8:
                batch_size = min(count, options.bulk_blocks)
                row["blocks_per_call"] = batch_size
                for i in range(0, count, batch_size):
                    batch = reports[i:i + batch_size]
                    if options.sender == "python":
                        for report in batch:
                            t._guard.check(report, bulk=True)
                    data = b"".join(batch)
                    before = time.perf_counter_ns()
                    send(data)
                    latency.append(time.perf_counter_ns() - before)
                    bulk_sent += len(batch)
                    heartbeat()
            elif native is not None:
                for i in range(0, count, 2048):
                    if stop.is_set():
                        break
                    _, samples = native.send(reports[i:i + 2048])
                    latency.extend(samples)
                    heartbeat()
            else:
                for i in range(0, count, blocks):
                    if stop.is_set():
                        break
                    batch = reports[i:i + blocks]
                    if options.sender == "python":
                        for report in batch:
                            t._guard.check(report, ep0=True)
                    before = time.perf_counter_ns()
                    send(b"".join(batch))
                    latency.append(time.perf_counter_ns() - before)
        finally:
            stop.set()
            if worker is not None:
                worker.join()
            elapsed = (time.perf_counter_ns() - start) / 1e9 if start is not None else 0.0
            row["sent"] = bulk_sent if mode == 8 else len(latency) * blocks
            seen, bad, actual, first, last, *extra = _control(t, 0, cookie, count, crc, timeout_s, side)
            row.update(seen=seen, bad=bad, crc32=actual, first_tick_ms=first, last_tick_ms=last,
                       device_span_ms=(last - first) & 0xFFFFFFFF)
    if errors:
        raise errors[0]
    if side:
        row.update(side_sent=sent_side, side_seen=extra[0], side_bad=extra[1], side_crc32=extra[2],
                   expected_side_crc32=side_crc)
        if (not sent_side or (mode == 5 and sent_side != count)
                or extra != [sent_side, 0, side_crc]):
            raise RuntimeError("EP2 独立计数或 CRC32 不符，已停止测速")
    if (row["sent"], seen, bad, actual) != (len(reports), len(reports), 0, crc):
        raise RuntimeError("设备收到的包数、错误数或 CRC32 不符，已停止测速")
    latency.sort()
    rate = (seen + sent_side) / elapsed
    row.update(ok=True, elapsed_s=elapsed, reports_per_s=rate, report_Bps=rate * c.REPORT_SIZE,
               ep0_Bps=(seen - bulk_sent) * c.REPORT_SIZE / elapsed, ep2_Bps=sent_side * c.REPORT_SIZE / elapsed,
               bulk_Bps=bulk_sent * c.REPORT_SIZE / elapsed, calls=len(latency),
               payload_Bps=rate * c.EP0_BENCH_PAYLOAD,
               latency_us={f"p{q}": latency[(q * len(latency) - 1) // 100] / 1000
                           for q in (50, 95, 99, 100)} if latency else {})


def run_benchmark(transport: Transport, set_output_report: Callable[[bytes], None],
                  counts: Sequence[int] | None = None, *, timeout_s: float = 2.0,
                  options: Options = Options(), native=None, heartbeat=lambda: None,
                  feature_bytes: int | None = None, bulk_send: Callable[[bytes], None] | None = None) -> dict:
    """Caller owns an idle transport. Callback accepts one checked HID report without its ID."""
    options.validate()
    if (options.sender in ("hidd", "ioctl")) != (native is not None):
        raise ValueError("原生发送器与参数不符")
    if counts is None:
        counts = (1, 160, 1600, 16000) if options.blocks > 1 else DEFAULT_COUNTS
    counts = _counts(counts)
    if options.blocks > 1:
        if any(n % options.blocks for n in counts[1:]):
            raise ValueError("Feature 的包数必须是 16 的倍数")
    result = dict(ok=False, prebuilt=True, report_bytes=c.REPORT_SIZE, payload_bytes=c.EP0_BENCH_PAYLOAD,
                  mode=options.mode, sender=options.sender, depth=options.depth, rounds=[])
    try:
        # A stale HELLO must not authorize a session on the currently connected firmware.
        for _ in range(64):
            if transport.read_nowait() is None:
                break
        else:
            raise RuntimeError("屏幕仍在持续上报，无法确认设备空闲")
        hello = p.parse_hello(_request(transport, c.RT_HELLO, b"", timeout_s))
        if (not hello or (hello.proto_version, hello.patch_version) != (2, 5)
                or not hello.flags2 & c.FLAG2_EP0_BENCH):
            raise RuntimeError("需要明确支持 EP0_BENCH 的 V5 实验固件")
        result.update(proto=hello.proto_version, patch=hello.patch_version, flags2=hello.flags2)
        if options.mode != "output" and not hello.flags2 & c.FLAG2_EP0_LAB:
            raise RuntimeError("此模式需要 EP0 LAB 固件")
        options = replace(options, wide=bool(hello.flags2 & c.FLAG2_EP0_WIDE))
        if options.mode == "bulk":
            if not options.wide or not hello.flags2 & c.FLAG2_BULK_BENCH or bulk_send is None:
                raise RuntimeError("需要复合 Bulk 实验固件和独立的接口 1")
            set_output_report = bulk_send
            result["bulk_blocks"] = options.bulk_blocks
        if options.mode == "feature-dual" and not options.wide:
            raise RuntimeError("Feature 双通道需要 WIDE 固件")
        if options.blocks > 1:
            if feature_bytes is not None and options.blocks * c.REPORT_SIZE != feature_bytes:
                raise RuntimeError("系统 Feature 长度与固件能力不一致")
            if any(n % options.blocks for n in counts[1:]):
                raise RuntimeError(f"本固件的 Feature 包数必须是 {options.blocks} 的倍数")
            counts = (options.blocks, *counts[1:])
        for count in counts:
            row = dict(count=count, ok=False)
            result["rounds"].append(row)
            _measure(transport, set_output_report, row, timeout_s, options, native, heartbeat)
        result["ok"] = True
    except (OSError, RuntimeError, Neos75Error) as exc:
        result["error"] = str(exc)
    return result


def _worker(counts, tx, options=Options()):
    """Keep all native I/O in a disposable child. HidD_SetOutputReport has no timeout argument."""
    if sys.platform == "darwin":
        from hwtest.ep0_macos import worker
        return worker(counts, tx, options, run_benchmark)
    import ctypes
    from ctypes import wintypes as w
    from neos75screen._win32 import WindowsTransport, enumerate_screens

    try:
        screens = enumerate_screens()
        if len(screens) != 1:
            raise RuntimeError(f"需要唯一的 Neos75 屏幕接口，检测到 {len(screens)} 个")
        hid = ctypes.WinDLL("hid", use_last_error=True)
        write = hid.HidD_SetFeature if options.blocks > 1 else hid.HidD_SetOutputReport
        write.argtypes = [w.HANDLE, w.LPCVOID, w.ULONG]
        write.restype = ctypes.c_ubyte
        # A Page 5 upload can still hold HID after the service reports a stopped runner.
        with WindowsTransport(os.fsdecode(screens[0].path), exclusive=True) as t, ExitStack() as stack:
            native = feature_bytes = None
            if options.blocks > 1:
                from neos75screen._win32 import _HidpCaps, _hid, _HIDP_STATUS_SUCCESS
                data, caps = ctypes.c_void_p(), _HidpCaps()
                if not _hid.HidD_GetPreparsedData(t._handle, ctypes.byref(data)):
                    raise RuntimeError("读取 HID 描述符失败")
                try:
                    if (_hid.HidP_GetCaps(data, ctypes.byref(caps)) != _HIDP_STATUS_SUCCESS
                            or caps.FeatureReportByteLength not in (1025, 2049)):
                        raise RuntimeError(f"Feature 长度不匹配，系统报告 {caps.FeatureReportByteLength} B")
                    feature_bytes = caps.FeatureReportByteLength - 1
                finally:
                    _hid.HidD_FreePreparsedData(data)
            if options.sender in ("hidd", "ioctl"):
                from hwtest.ep0_native import NativeSender
                native = stack.enter_context(NativeSender(t._handle, options.sender, options.depth,
                                                         feature=options.blocks > 1, feature_bytes=feature_bytes))
            heartbeat = time.monotonic()

            def tick() -> None:
                nonlocal heartbeat
                if time.monotonic() - heartbeat > 0.5:
                    tx.send(None)
                    heartbeat = time.monotonic()

            def send(report: bytes) -> None:
                packet = bytes([c.REPORT_ID]) + report
                if not write(t._handle, packet, len(packet)):
                    raise ctypes.WinError(ctypes.get_last_error())
                tick()

            bulk_send = None
            if options.mode == "bulk":
                from hwtest.bulk_winusb import open_bulk
                bulk_send = stack.enter_context(open_bulk())
            result = run_benchmark(t, send, counts, options=options, native=native, heartbeat=tick,
                                   feature_bytes=feature_bytes, bulk_send=bulk_send)
    except Exception as exc:
        result = dict(ok=False, error=str(exc))
    tx.send(result)


class _StillBusy(RuntimeError):
    """Do not restart the runner until the worker has released its handle."""


def _isolated(counts, options=Options()):
    ctx = multiprocessing.get_context("spawn")
    rx, tx = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_worker, args=(counts, tx, options), daemon=True)
    with rx, tx:
        worker.start()
        tx.close()
        try:
            while rx.poll(8):
                result = rx.recv()
                if result is not None:
                    return result
            raise TimeoutError("测速进程超过 8 秒无进展，已中止")
        finally:
            worker.join(0.5)
            if worker.is_alive():
                worker.kill()
                worker.join(2)
                if worker.is_alive():
                    raise _StillBusy("无法确认测速进程已释放屏幕，已跳过自动恢复显示")


@contextmanager
def paused_screen():
    sys.path.insert(0, str(ROOT / "tools"))
    import dfu_ops
    import patch_screen

    client, resume = None, False
    try:
        with dfu_ops.FlashMutex():
            dfu_ops.require_hid_ready()
            if dfu_ops.aula_hub_running():
                raise RuntimeError("请先退出 Aula Hub")
            client, prior_runner, _ = patch_screen.pause_service()
            resume = bool(prior_runner)
            for directory in dfu_ops.device_directories():
                status = dfu_ops.running_service_status(directory)
                if status and (status["runner"].get("state") != "stopped"
                               or status["device"].get("state") not in ("idle", "disconnected", "absent")):
                    raise RuntimeError("屏幕仍由服务占用，已中止测速")
            yield
    except _StillBusy:
        resume = False
        raise
    finally:
        patch_screen.resume_service(client, resume)


def _exclusive(counts, options=Options(), matrix=None):
    with paused_screen():
        if matrix is None:
            return _isolated(counts, options)
        results = []
        for opt in matrix:
            print(f"{opt.mode} {opt.sender} depth={opt.depth} batch={opt.bulk_blocks if opt.mode == 'bulk' else '-'}",
                  file=sys.stderr, flush=True)
            result = _isolated(counts, opt)
            results.append(result)
            print([round(row["report_Bps"]/1000, 1) for row in result.get("rounds", []) if row["ok"]],
                  file=sys.stderr, flush=True)
            if not result["ok"]:
                break
        return dict(ok=all(item["ok"] for item in results), results=results)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--counts", type=int, nargs="+", help="各轮 64 B 块数，自动补一次单报告校验")
    parser.add_argument("--mode", choices=_MODES, default="feature" if sys.platform == "darwin" else "output")
    parser.add_argument("--bulk-blocks", type=int, default=1024, help="每批提交的 64 B 块数，最大 1024")
    parser.add_argument("--sender", choices=("python", "precheck", "hidd", "ioctl"), default="python")
    parser.add_argument("--depth", type=int, choices=(1, 2, 4, 8), default=1)
    parser.add_argument("--matrix", choices=("host", "lab", "bulk"), help="对比主机、通道或 Bulk 批量，失败即停止")
    args = parser.parse_args(argv)
    try:
        if sys.platform not in ("win32", "darwin"):
            raise RuntimeError("本工具支持 Windows 和 macOS")
        with redirect_stdout(sys.stderr):
            opts = Options("bulk" if args.matrix == "bulk" else args.mode, args.sender,
                           args.depth, bulk_blocks=args.bulk_blocks)
            opts.validate()
            if sys.platform == "darwin" and (args.matrix == "host" or opts.sender not in ("python", "precheck")
                    or opts.mode in ("output", "dual", "early")):
                raise ValueError("macOS 无法指定 EP0 Output 路由或 Windows 原生发送器")
            counts = _counts(args.counts or ((1, 160, 1600, 16000) if opts.blocks > 1 else DEFAULT_COUNTS))
            if any(n % opts.blocks for n in counts[1:]):
                raise ValueError("Feature 的包数必须是 16 的倍数")
            matrix = None
            if args.matrix == "host":
                if opts.mode in ("ep2", "bulk"):
                    raise ValueError("此模式没有 EP0 发送器对照组")
                matrix = [Options(opts.mode, s) for s in ("python", "precheck", "hidd")]
                matrix.extend(Options(opts.mode, "ioctl", d) for d in (1, 2, 4, 8))
            if args.matrix == "lab":
                modes = ("ep2", "feature-late", "feature") if sys.platform == "darwin" else (
                    "output", "early", "ep2", "dual", "feature-late", "feature")
                matrix = [Options(mode=m) for m in modes]
                if not args.counts:
                    counts = (1, 160, 1600, 16000)
                if any(n % 16 for n in counts[1:]):
                    raise ValueError("LAB 对照实验包数必须是 16 的倍数")
            if args.matrix == "bulk":
                matrix = [replace(opts, bulk_blocks=n) for n in (1, 16, 64, 256, 1024)]
            result = _exclusive(counts, opts, matrix)
    except Exception as exc:
        result = dict(ok=False, error=str(exc) or type(exc).__name__)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
