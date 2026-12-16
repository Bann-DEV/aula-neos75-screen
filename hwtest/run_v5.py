"""Hardware verification & v4-vs-v5 benchmark suite for AULA Neos75 screen firmware (100% RAM-only, zero flash writes).

This script NEVER flashes firmware and NEVER writes config/external flash.
Workflow to verify & benchmark v5 on real hardware:
  1. Stop neos75d (or close desktop app), then baseline current v4 firmware:
       sdk/.venv/Scripts/python -B hwtest/run_v5.py --out v4_bench.json
  2. Flash v5 release safely via the standard gate/backup flasher:
       firmware/.venv/Scripts/python -B tools/patch_screen.py
  3. Verify all v5 Infra capabilities and compare side-by-side against v4:
       sdk/.venv/Scripts/python -B hwtest/run_v5.py --out v5_bench.json --compare v4_bench.json
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from PIL import Image, ImageDraw

from neos75screen import ButtonEvent, Screen
from neos75screen.imaging import encode_jpeg


def _make_full_frames(count: int, quality: int) -> list[bytes]:
    frames: list[bytes] = []
    for i in range(count):
        img = Image.new("RGB", (480, 360), (14, 18, 26))
        d = ImageDraw.Draw(img)
        for band in range(6):
            y0 = band * 60
            c = ((i * 37 + band * 40) % 220 + 20, (band * 35 + 60) % 240, (240 - band * 30) % 240)
            d.rectangle((0, y0, 479, y0 + 58), fill=c)
        d.ellipse((40 + (i * 29) % 320, 60, 140 + (i * 29) % 320, 260), fill=(250, 250, 255))
        frames.append(encode_jpeg(img, quality, optimize=True))
    return frames


def _make_spectrum_jpegs(count: int, quality: int, w: int = 320, h: int = 64, bars: int = 24) -> list[bytes]:
    out: list[bytes] = []
    bw = (w - (bars - 1) * 3) / bars
    for seed in range(count):
        rng = random.Random(seed)
        img = Image.new("RGB", (w, h), (10, 12, 18))
        d = ImageDraw.Draw(img)
        for b in range(bars):
            v = max(0.08, min(1.0, 0.55 - b * 0.014 + rng.uniform(-0.25, 0.25)))
            x0 = int(b * (bw + 3))
            d.rectangle((x0, int(h - v * (h - 2)), int(x0 + bw), h - 1), fill=(96, 220, 255))
        out.append(encode_jpeg(img, quality, optimize=True))
    return out


def _make_multi_tiles(count: int, quality: int) -> list[list[tuple[bytes, int, int]]]:
    coords = [(16, 16), (200, 16), (384, 16), (200, 280)]
    batches: list[list[tuple[bytes, int, int]]] = []
    for i in range(count):
        batch: list[tuple[bytes, int, int]] = []
        for k, (x, y) in enumerate(coords):
            img = Image.new("RGB", (64, 32), ((i * 23 + k * 50) % 255, (k * 70 + 30) % 255, (i * 41) % 255))
            d = ImageDraw.Draw(img)
            d.line((0, 0, 63, 31), fill=(255, 255, 255), width=2)
            batch.append((encode_jpeg(img, quality, optimize=True), x, y))
        batches.append(batch)
    return batches


def _make_solid_spectrum_rects(count: int, x0: int = 80, y0: int = 160, w: int = 320, h: int = 64,
                               bars: int = 24) -> list[list[tuple[int, int, int, int, int]]]:
    out: list[list[tuple[int, int, int, int, int]]] = []
    step = w // bars
    bw = max(2, step - 3)
    bg = 0x0841
    fg = 0x56DF
    for seed in range(count):
        rng = random.Random(seed)
        rects: list[tuple[int, int, int, int, int]] = [(x0, y0, w, h, bg)]
        for b in range(bars):
            bh = max(2, int(h * max(0.08, min(1.0, 0.55 - b * 0.014 + rng.uniform(-0.25, 0.25)))))
            rects.append((x0 + b * step, y0 + h - bh, bw, bh, fg))
        out.append(rects)
    return out


def _bench(fn, items) -> dict[str, float]:
    decode_ms: list[int] = []
    t0 = time.perf_counter()
    for item in items:
        res = fn(item)
        if not res.shown:
            raise RuntimeError(f"frame not shown: {res}")
        if res.decode_ms is not None:
            decode_ms.append(res.decode_ms)
    elapsed = time.perf_counter() - t0
    return {
        "count": len(items),
        "elapsed_s": round(elapsed, 4),
        "fps": round(len(items) / elapsed, 2),
        "avg_decode_ms": round(statistics.mean(decode_ms), 2) if decode_ms else 0.0,
    }


def _print_comparison(cur: dict, base: dict) -> None:
    print("\n=== Side-by-Side Comparison (Baseline vs Current) ===")
    b_bench = base.get("benchmarks", {})
    c_bench = cur.get("benchmarks", {})
    for key in sorted(set(b_bench) | set(c_bench)):
        bv = b_bench.get(key, {}).get("fps")
        cv = c_bench.get(key, {}).get("fps")
        if bv and cv:
            ratio = cv / bv
            print(f"  {key:28s}: {bv:6.2f} -> {cv:6.2f} fps  ({ratio:.2f}x)")
        elif cv:
            print(f"  {key:28s}:   (v5) -> {cv:6.2f} fps")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quality", type=int, default=85, help="JPEG quality (default: 85)")
    ap.add_argument("--frames", type=int, default=20, help="full frames per pass (default: 20)")
    ap.add_argument("--regions", type=int, default=40, help="region/fill iterations per pass (default: 40)")
    ap.add_argument("--skip-backlight", action="store_true", help="skip live PWM backlight sweep")
    ap.add_argument("--out", type=Path, help="write JSON benchmark & verification report to this path")
    ap.add_argument("--compare", type=Path, help="optional baseline JSON report (e.g. v4) to diff against")
    args = ap.parse_args(argv)

    full_frames = _make_full_frames(args.frames, args.quality)
    spec_jpegs = _make_spectrum_jpegs(args.regions, args.quality)
    multi_tiles = _make_multi_tiles(args.regions, args.quality)
    solid_bars = _make_solid_spectrum_rects(args.regions)

    report: dict = {"benchmarks": {}, "checks": {}}
    with Screen.open() as screen:
        hello = screen.capabilities
        version = screen.version()
        report["device"] = {
            "model": version.model,
            "build": version.build,
            "hello": asdict(hello),
        }
        print(f"Device: {version.model} / {version.build}")
        print(f"HELLO : proto={hello.proto_version} patch={hello.patch_version} flags=0x{hello.flags:02X} "
              f"flags2=0x{hello.flags2:02X} region_px={hello.max_region_pixels} "
              f"cache_pool={hello.cache_pool_bytes} ring={hello.rx_ring_slots}")
        if not hello.realtime:
            print("ERROR: stock firmware detected; flash patched firmware first.", file=sys.stderr)
            return 2

        screen.enter()
        assert screen.show_jpeg(full_frames[0]).shown

        for win in (1, 2):
            screen.ack_window = win
            res_full = _bench(screen.show_jpeg, full_frames)
            res_full["avg_kb"] = round(statistics.mean(len(f) for f in full_frames) / 1000, 2)
            report["benchmarks"][f"full_480x360_w{win}"] = res_full
            print(f"  full 480x360 (w={win})        : {res_full['fps']:6.2f} fps  "
                  f"decode={res_full['avg_decode_ms']:4.1f} ms  avg={res_full['avg_kb']:.1f} KB")

            if hello.region:
                res_spec = _bench(lambda j: screen.show_region(j, 80, 160), spec_jpegs)
                res_spec["avg_kb"] = round(statistics.mean(len(f) for f in spec_jpegs) / 1000, 2)
                report["benchmarks"][f"region_320x64_w{win}"] = res_spec
                print(f"  region 320x64 (w={win})       : {res_spec['fps']:6.2f} fps  "
                      f"decode={res_spec['avg_decode_ms']:4.1f} ms  avg={res_spec['avg_kb']:.1f} KB")

        screen.ack_window = 2
        if hello.region:
            # 4 disjoint 64x32 regions: sequential vs v5 batch ('UM')
            def _send_seq(batch):
                last = None
                for jpg, x, y in batch:
                    last = screen.show_region(jpg, x, y)
                    if not last.shown:
                        return last
                return last

            res_seq = _bench(_send_seq, multi_tiles)
            report["benchmarks"]["multi4_sequential"] = res_seq
            print(f"  4x 64x32 sequential (UR)   : {res_seq['fps']:6.2f} fps")

            if hello.batch_region:
                res_batch = _bench(screen.show_regions, multi_tiles)
                report["benchmarks"]["multi4_batch_UM"] = res_batch
                speedup = res_batch["fps"] / max(res_seq["fps"], 0.01)
                print(f"  4x 64x32 batch (UM)        : {res_batch['fps']:6.2f} fps  ({speedup:.2f}x vs UR)")

            if hello.max_region_pixels >= 82944:
                big = encode_jpeg(Image.new("RGB", (288, 288), (40, 180, 120)), args.quality, optimize=True)
                r_big = screen.show_region(big, 96, 36)
                assert r_big.shown, r_big
                report["checks"]["v5_oversized_region_288x288"] = True
                print(f"  v5 region 288x288 (82944px): PASS ({len(big)} B, decode={r_big.decode_ms} ms)")

        if hello.solid_fill:
            res_fill = _bench(screen.fill_rects, solid_bars)
            report["benchmarks"]["solid_fill_24bars_UF"] = res_fill
            print(f"  solid fill 24-bar (UF)     : {res_fill['fps']:6.2f} fps  "
                  f"decode={res_fill['avg_decode_ms']:4.1f} ms  (254 B/frame)")

        if hello.live_backlight and not args.skip_backlight:
            seq_pcts = (0, 25, 60, 100)
            for pct in seq_pcts:
                bl = screen.set_backlight(pct)
                assert bl.percent == pct and bl.override is True, bl
                time.sleep(0.15)
            restored = screen.set_backlight(None)
            assert restored.override is False, restored
            report["checks"]["live_backlight_sweep"] = {"restored_percent": restored.percent}
            print(f"  RAM PWM backlight sweep    : PASS (restored stock {restored.percent}%, 0 flash writes)")

        if hello.button_events:
            got: list[ButtonEvent] = []
            ev_ready = threading.Event()
            screen.on_button(lambda ev: (got.append(ev), ev_ready.set()))
            screen.inject_button(3, hold=True)
            ok = ev_ready.wait(1.0)
            assert ok and got and got[-1].button == 3 and got[-1].action == 2 and got[-1].taken, got
            report["checks"]["button_inject_and_event"] = asdict(got[-1])
            print(f"  button inject (31 -> 23)   : PASS ({got[-1]})")

        if hello.hw_diag:
            diag = screen.diag()
            report["checks"]["hw_diag"] = asdict(diag)
            assert diag.direct_fb and diag.overflow_count == 0 and diag.lcd_l0_addr == diag.front_addr, diag
            print(f"  hw_diag (09)               : PASS (direct_fb={diag.direct_fb}, overflows={diag.overflow_count}, "
                  f"dma2d={diag.dma2d_ops}, flips={diag.flips}, ring_peak={diag.ring_peak}/{hello.rx_ring_slots}, "
                  f"tx_peak={diag.tx_peak}/32)")

        st = screen.status()
        report["status"] = asdict(st)
        print(f"  device status              : ok={st.frames_ok} err={st.frames_err} last_err={st.last_error}")
        screen.leave()

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved report -> {args.out}")
    if args.compare is not None and args.compare.is_file():
        _print_comparison(report, json.loads(args.compare.read_text(encoding="utf-8")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
