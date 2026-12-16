"""Time screen frame-done replies on the same device with BA and dual HID."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from dataclasses import asdict
from datetime import datetime
import json
import math
from pathlib import Path
import statistics
import sys
import time

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "sdk" / "src"), str(root)]

from hwtest.bench_ep0 import paused_screen
from hwtest.run_v5 import _make_spectrum_jpegs
from neos75screen import Screen, transport
from neos75screen.errors import DeviceLost
from neos75screen.imaging import encode_jpeg
from PIL import Image, ImageDraw


def _full(index: int, detail: int) -> bytes:
    # Keep luminance stable. Move the marker on a fixed, pre-rendered background.
    image = Image.new("RGB", (480, 360), (15, 24, 39))
    d = ImageDraw.Draw(image)
    rows, cols = ((6, 1), (6, 3), (12, 10))[detail]
    h, w = 360 // rows, 480 // cols
    for row in range(rows):
        for col in range(cols):
            d.rounded_rectangle((w*col+2, h*row+2, w*(col+1)-3, h*(row+1)-3), radius=8,
                                fill=(20 + (col*13 + row*7) % 60, 80 + row*8, 190 - col*9))
    x = 238 + int(146 * math.sin(index / 13))
    d.ellipse((x-48, 132, x+48, 228), fill=(246, 244, 221))
    return encode_jpeg(image, 85, optimize=True)


def _failures(exc: BaseException | None) -> list[dict]:
    """Keep the initiating I/O error even if fallback or LEAVE failed afterwards."""
    chain = []
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        stamp = getattr(exc, "dual_hid_failed_at_ns", None)
        chain.append(dict(type=type(exc).__name__, message=str(exc),
                          stage=getattr(exc, "dual_hid_stage", None),
                          failed_at=datetime.fromtimestamp(stamp / 1e9).astimezone().isoformat(
                              timespec="milliseconds") if stamp is not None else None,
                          winerror=getattr(exc, "winerror", None)))
        if isinstance(exc, DeviceLost):
            exc = exc.cause
        else:
            exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return chain[::-1]


def _measure(screen, label, frames, send, dual, *, progress=None):
    screen.use_dual_hid = dual
    before = screen.dual_hid_frames
    rows = []
    start = time.perf_counter()
    for index, frame in enumerate(frames, 1):
        if progress is not None:
            progress.update(case=label, mode="dual" if dual else "BA", frame=index, bytes=len(frame))
        t0 = time.perf_counter()
        result = send(frame)
        elapsed = (time.perf_counter() - t0) * 1000
        if not result.shown or screen.dual_hid_error:
            raise RuntimeError(f"{label}: {result}, {screen.dual_hid_error}")
        if progress is not None:
            if result.seq != (progress["last_seq"] + 1) % 65536:
                raise RuntimeError(f"帧序号不连续 {progress['last_seq']} → {result.seq}")
            progress.update(last_seq=result.seq, dual_frames=screen.dual_hid_frames)
        rows.append(dict(seq=result.seq, bytes=len(frame), ms=elapsed, decode_ms=result.decode_ms))
    duration = time.perf_counter() - start
    if screen.dual_hid_frames - before != (len(rows) if dual else 0):
        raise RuntimeError("双通道完成帧数不匹配")
    return dict(case=label, mode="dual" if dual else "BA", fps=len(rows)/duration,
                mean_bytes=statistics.mean(row["bytes"] for row in rows),
                mean_ms=duration*1000/len(rows), mean_decode_ms=statistics.mean(row["decode_ms"] for row in rows),
                p95_ms=sorted(row["ms"] for row in rows)[math.ceil(len(rows)*0.95)-1], frames=rows)


def benchmark(count: int, dual_only: bool, *, progress=None) -> dict:
    if progress is None:
        progress = {}
    light = [_full(i, 0) for i in range(count)]
    full = [_full(i, 1) for i in range(count)]
    dense = [_full(i, 2) for i in range(count)]
    regions = _make_spectrum_jpegs(count, 85)
    with paused_screen():
        if len(transport.enumerate_screens()) != 1:
            raise RuntimeError("需要唯一的屏幕设备")
        try:
            with Screen.open() as screen:
                return _run(screen, light, full, dense, regions, dual_only, progress)
        except Exception as exc:
            progress["failed_at"] = datetime.now().astimezone().isoformat(timespec="milliseconds")
            # Keep the device lock while a possibly rebooted screen re-enumerates.
            if isinstance(exc, (DeviceLost, OSError)):
                time.sleep(20)
            raise


def _run(screen, light, full, dense, regions, dual_only, progress):
    version = screen.capabilities.patch_version
    progress.update(patch_version=version, flags2=screen.capabilities.flags2)
    if not screen.dual_hid_active:
        raise RuntimeError("需要双通道固件和 2048 B HID Feature 支持")
    screen.ack_window = 3
    screen.enter()
    diag0, st0 = screen.diag(), screen.status()
    progress.update(status_before=asdict(st0), diag_before=asdict(diag0),
                    case="warmup", mode="dual", frame=1, bytes=len(full[0]))
    first = screen.show_jpeg(full[0])
    if not first.shown or screen.dual_hid_frames != 1:
        raise RuntimeError(f"双通道首帧未显示 {first} {screen.dual_hid_error}")
    progress.update(last_seq=first.seq, dual_frames=screen.dual_hid_frames)
    results = []
    for label, frames, send in (("480x360-light", light, screen.show_jpeg),
                                 ("480x360", full, screen.show_jpeg),
                                 ("480x360-dense", dense, screen.show_jpeg),
                                 ("320x64", regions, lambda data: screen.show_region(data, 80, 160))):
        for dual in ([True] if dual_only else [False, True]):
            row = _measure(screen, label, frames, send, dual, progress=progress)
            results.append(row)
            print(label, row["mode"], round(row["fps"], 2), "fps", file=sys.stderr, flush=True)
    progress.update(case="final_checks", frame=None, bytes=None, mode=None)
    st1, diag1 = screen.status(), screen.diag()
    expected = 1 + sum(len(r["frames"]) for r in results)
    # Only full frames flip. Region updates copy into the current front buffer.
    blits = sum(len(r["frames"]) for r in results if r["case"] == "320x64")
    if (st1.frames_err != st0.frames_err or st1.frames_ok - st0.frames_ok != expected
            or diag1.overflow_count != diag0.overflow_count or diag1.flips - diag0.flips != expected - blits
            or diag1.dma2d_ops - diag0.dma2d_ops != blits):
        raise RuntimeError(f"设备计数异常 {st0} {st1} {diag0} {diag1}")
    return dict(ok=True, patch_version=version, flags2=screen.capabilities.flags2, dual_frames=screen.dual_hid_frames,
                status=[asdict(st0), asdict(st1)], diag=[asdict(diag0), asdict(diag1)], results=results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--frames", type=int, default=20)
    ap.add_argument("--dual-only", action="store_true")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    if not 1 <= args.frames <= 500:
        ap.error("--frames must be in 1..500")
    progress = {}
    try:
        with redirect_stdout(sys.stderr):
            data = benchmark(args.frames, args.dual_only, progress=progress)
    except Exception as exc:
        data = dict(ok=False, error=str(exc) or type(exc).__name__,
                    failures=_failures(exc), progress=progress)
    encoded = json.dumps(data, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(encoded + "\n", encoding="utf-8")
    if not args.out or not data["ok"]:
        print(encoded)
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
