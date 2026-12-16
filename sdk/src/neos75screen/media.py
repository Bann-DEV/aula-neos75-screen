"""Generalized media decoding and stock Page 5 container encoding.

Supports static images (JPEG, PNG, WebP, BMP, TIFF, ICO, SVG), animated images (GIF, animated WebP,
APNG / animated PNG, multi-page TIFF), and short videos (MP4, WebM, MOV, M4V, MKV, AVI, OGV).

- Animated & static raster images are decoded directly in Python via Pillow (zero extra dependencies).
- Videos use `ffmpeg` when available on PATH, and otherwise use the desktop Electron renderer
  or the standalone Chrome/Edge CDP backend.
- `prepare_stock_media()` packages single-frame media into the stock static wallpaper stream (`B0`)
  and multi-frame media (2..256 frames) into the stock `UB` multi-frame JPEG container (`FC`),
  automatically fitting within the device's reported flash budget (`image_space` / `gif_space`).
"""
from __future__ import annotations

import base64
import contextlib
import http.server
import io
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps, ImageSequence

from . import constants as c
from . import protocol as p
from .imaging import Fit, clamp_crop, encode_jpeg, prepare_image

ANIMATED_IMAGE_EXTS = (".gif", ".webp", ".apng", ".png", ".tif", ".tiff")
STATIC_IMAGE_EXTS = (".jpg", ".jpeg", ".bmp", ".ico", ".ppm", ".pgm", ".pbm")
SVG_EXTS = (".svg",)
VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi", ".ogv")
RASTER_EXTS = (*ANIMATED_IMAGE_EXTS, *STATIC_IMAGE_EXTS)
IMAGE_EXTS = (*RASTER_EXTS, *SVG_EXTS)
MEDIA_EXTS = (*ANIMATED_IMAGE_EXTS, *VIDEO_EXTS, *STATIC_IMAGE_EXTS, *SVG_EXTS)
MEDIA_EXT_NAMES = tuple(ext.lstrip(".") for ext in MEDIA_EXTS)

MediaKind = Literal["static", "animated", "video"]

_DEFAULT_FRAME_MS = 100
_MIN_FRAME_MS = 10
_QUALITY_LADDER = (85, 78, 70, 62, 54, 46, 38, 32)
_VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}


@dataclass(frozen=True)
class MediaClip:
    """Decoded media frames in RGB ready for either live PC-RAM streaming or stock flash encoding."""

    frames: list[Image.Image]
    durations_ms: list[int]
    kind: MediaKind
    source_frames: int
    source_duration_ms: int
    clipped: bool = False
    extractor: str = "pillow"

    @property
    def is_animated(self) -> bool:
        return len(self.frames) >= 2

    @property
    def duration_ms(self) -> int:
        return sum(self.durations_ms)


@dataclass(frozen=True)
class StockMediaPayload:
    """Ready-to-send BA payload for stock Page 5 (either static B0 or animated FC)."""

    stream_type: int
    stream: bytes
    kind: MediaKind
    frames: int
    width: int
    height: int
    duration_ms: int
    quality: int
    total_bytes: int
    source_frames: int
    source_duration_ms: int
    clipped: bool
    extractor: str

    def summary(self, space: int | None = None) -> dict[str, object]:
        out: dict[str, object] = {
            "mode": "animated" if self.stream_type == c.STREAM_GIF else "static",
            "stream_type": f"0x{self.stream_type:02X}",
            "kind": self.kind,
            "frames": self.frames,
            "source_frames": self.source_frames,
            "width": self.width,
            "height": self.height,
            "duration_ms": self.duration_ms,
            "source_duration_ms": self.source_duration_ms,
            "quality": self.quality,
            "bytes": self.total_bytes,
            "clipped": self.clipped,
            "extractor": self.extractor,
        }
        if space is not None:
            out["space"] = space
        return out


def is_video_path(path: str | os.PathLike) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXTS


def is_svg_path(path: str | os.PathLike) -> bool:
    return Path(path).suffix.lower() in SVG_EXTS


def is_raster_path(path: str | os.PathLike) -> bool:
    return Path(path).suffix.lower() in RASTER_EXTS


def is_media_path(path: str | os.PathLike) -> bool:
    return Path(path).suffix.lower() in MEDIA_EXTS


def _to_rgb_on_black(frame: Image.Image) -> Image.Image:
    if frame.mode == "RGB" and "transparency" not in frame.info:
        return frame.copy()
    rgba = frame.convert("RGBA")
    bg = Image.new("RGB", rgba.size, (0, 0, 0))
    bg.paste(rgba, mask=rgba.split()[3])
    return bg


def _subsample_frames(frames: list[Image.Image], durations_ms: list[int],
                      target_count: int) -> tuple[list[Image.Image], list[int]]:
    """Evenly reduce `frames` to `target_count`, accumulating dropped durations into kept frames."""
    n = len(frames)
    if n <= target_count:
        return frames, durations_ms
    if target_count < 1:
        raise ValueError("target_count must be >= 1")
    if target_count == 1:
        return [frames[0]], [sum(durations_ms)]
    indices = [int(i * n / target_count) for i in range(target_count)]
    # Ensure strictly increasing indices in case of rounding ties.
    for i in range(1, len(indices)):
        if indices[i] <= indices[i - 1]:
            indices[i] = min(n - 1, indices[i - 1] + 1)
    kept_frames: list[Image.Image] = []
    kept_durs: list[int] = []
    for pos, idx in enumerate(indices):
        end = indices[pos + 1] if pos + 1 < len(indices) else n
        kept_frames.append(frames[idx])
        kept_durs.append(max(_MIN_FRAME_MS, sum(durations_ms[idx:end])))
    return kept_frames, kept_durs


def _coalesce_fps(frames: list[Image.Image], durations_ms: list[int],
                  max_fps: float, preserve_animated: bool) -> tuple[list[Image.Image], list[int]]:
    """Merge consecutive short frames so playback does not exceed `max_fps` while keeping timing exact."""
    if len(frames) <= 2 or max_fps <= 0:
        return frames, durations_ms
    min_ms = 1000.0 / max_fps
    out_frames: list[Image.Image] = [frames[0]]
    out_durs: list[int] = [durations_ms[0]]
    for frame, dur in zip(frames[1:], durations_ms[1:]):
        if out_durs[-1] < min_ms:
            out_durs[-1] += dur
        else:
            out_frames.append(frame)
            out_durs.append(dur)
    if preserve_animated and len(out_frames) < 2 and len(frames) >= 2:
        half = max(_MIN_FRAME_MS, sum(durations_ms) // 2)
        return [frames[0], frames[-1]], [half, max(_MIN_FRAME_MS, sum(durations_ms) - half)]
    return out_frames, out_durs


def _load_pillow_media(path: Path, size: tuple[int, int] | None, fit: Fit, max_frames: int,
                       speed: float, max_fps: float | None,
                       zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> MediaClip:
    try:
        img = Image.open(path)
    except OSError as exc:
        raise ValueError(f"无法读取图片或动图文件 {path.name}：{exc}") from exc
    with img:
        n_frames = int(getattr(img, "n_frames", 1) or 1)
        if n_frames <= 1:
            fixed = ImageOps.exif_transpose(img)
            rgb = _to_rgb_on_black(fixed)
            if size is not None:
                rgb = prepare_image(rgb, size, fit, zoom=zoom, cx=cx, cy=cy)
            return MediaClip(
                frames=[rgb],
                durations_ms=[0],
                kind="static",
                source_frames=1,
                source_duration_ms=0,
                clipped=False,
                extractor="pillow",
            )
        default_ms = int(img.info.get("duration") or _DEFAULT_FRAME_MS)
        if default_ms <= 0:
            default_ms = _DEFAULT_FRAME_MS
        frames: list[Image.Image] = []
        durations: list[int] = []
        raw_total_ms = 0
        for raw_frame in ImageSequence.Iterator(img):
            dur = int(raw_frame.info.get("duration") or default_ms)
            if dur <= 0:
                dur = default_ms
            raw_total_ms += dur
            scaled = max(_MIN_FRAME_MS, int(round(dur / speed)))
            rgb = _to_rgb_on_black(raw_frame)
            if size is not None:
                rgb = prepare_image(rgb, size, fit, zoom=zoom, cx=cx, cy=cy)
            frames.append(rgb)
            durations.append(scaled)
        source_frames = len(frames)
        if max_fps is not None and max_fps > 0:
            frames, durations = _coalesce_fps(frames, durations, max_fps, preserve_animated=source_frames >= 2)
        if len(frames) > max_frames:
            frames, durations = _subsample_frames(frames, durations, max_frames)
        if source_frames >= 2 and len(frames) < 2 and max_frames >= 2:
            # Extremely rare degenerate case: keep a 2-frame loop.
            half = max(_MIN_FRAME_MS, sum(durations) // 2)
            frames = [frames[0], frames[0].copy()]
            durations = [half, max(_MIN_FRAME_MS, sum(durations) - half)]
        return MediaClip(
            frames=frames,
            durations_ms=durations,
            kind="animated" if len(frames) >= 2 else "static",
            source_frames=source_frames,
            source_duration_ms=raw_total_ms,
            clipped=False,
            extractor="pillow",
        )


def _compute_video_schedule(source_dur_s: float | None, start_s: float, max_duration_s: float | None,
                            max_frames: int, speed: float, max_fps: float | None) -> tuple[float, int, int, bool]:
    """Return `(clip_s, n_frames, frame_delay_ms, clipped)` for video frame extraction."""
    if source_dur_s is not None and source_dur_s > 0:
        if start_s >= source_dur_s:
            start_s = 0.0
        avail_s = max(0.1, source_dur_s - start_s)
        clip_s = min(avail_s, max_duration_s) if max_duration_s and max_duration_s > 0 else avail_s
        clipped = start_s > 0.05 or (source_dur_s - start_s) > clip_s + 0.25
    else:
        clip_s = float(max_duration_s) if max_duration_s and max_duration_s > 0 else 15.0
        clipped = False
    play_s = max(0.1, clip_s / speed)
    desired_fps = min(30.0, float(max_fps) if max_fps and max_fps > 0 else 15.0)
    out_fps = max(1.0, min(desired_fps, max_frames / play_s))
    n_frames = max(2, min(max_frames, int(round(play_s * out_fps))))
    frame_delay_ms = max(_MIN_FRAME_MS, int(round(1000.0 / out_fps)))
    return clip_s, n_frames, frame_delay_ms, clipped


def _probe_video_duration_ffmpeg(path: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                val = float(proc.stdout.strip())
                if val > 0:
                    return val
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(path)],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
            if m:
                return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def _extract_video_ffmpeg(path: Path, size: tuple[int, int], fit: Fit, max_frames: int,
                          speed: float, max_fps: float | None, start_s: float,
                          max_duration_s: float | None,
                          zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> MediaClip:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg not found")
    w, h = size
    z, x, y = clamp_crop(zoom, cx, cy)
    source_dur = _probe_video_duration_ffmpeg(path)
    clip_s, n_frames, frame_delay_ms, clipped = _compute_video_schedule(
        source_dur, start_s, max_duration_s, max_frames, speed, max_fps)
    src_fps = n_frames / max(0.1, clip_s)
    if fit == "contain":
        scale = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
    elif z == 1.0 and x == 0.5 and y == 0.5:
        scale = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    else:
        scale = (
            f"scale='max({w},round(iw*max({w}/iw,{h}/ih)*{z:.6f}))':"
            f"'max({h},round(ih*max({w}/iw,{h}/ih)*{z:.6f}))',"
            f"crop={w}:{h}:'round((iw-ow)*{x:.6f})':'round((ih-oh)*{y:.6f})'"
        )
    vf = f"fps={src_fps:.6f},{scale}"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error"]
    if start_s > 0:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", str(path), "-t", f"{clip_s:.3f}", "-vf", vf,
            "-frames:v", str(n_frames), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proc = subprocess.run(
        cmd, capture_output=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise ValueError(f"ffmpeg 解码视频失败：{err or proc.returncode}")
    frame_bytes = w * h * 3
    raw = proc.stdout
    count = len(raw) // frame_bytes
    if count <= 0:
        raise ValueError(f"视频 {path.name} 未提取到有效画面")
    frames = [
        Image.frombytes("RGB", (w, h), raw[i * frame_bytes:(i + 1) * frame_bytes])
        for i in range(count)
    ]
    durations = [frame_delay_ms] * count if count >= 2 else [0]
    return MediaClip(
        frames=frames,
        durations_ms=durations,
        kind="video" if count >= 2 else "static",
        source_frames=count,
        source_duration_ms=int(round((source_dur or clip_s) * 1000)),
        clipped=clipped,
        extractor="ffmpeg",
    )


def _make_media_http_handler(token: str, media_path: Path, html: bytes, content_type: str):
    """Range-capable localhost handler for zero-dependency CDP video/SVG frame extraction."""
    file_size = media_path.stat().st_size

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            req_path = self.path.split("?", 1)[0]
            if req_path == f"/{token}/extract.html":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return
            if req_path == f"/{token}/media":
                range_hdr = self.headers.get("Range")
                start, end = 0, file_size - 1
                status = 200
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[6:].split(",", 1)[0].strip()
                    lo, _, hi = spec.partition("-")
                    try:
                        if lo == "" and hi:
                            tail = int(hi)
                            start = max(0, file_size - tail)
                        else:
                            start = int(lo)
                            if hi:
                                end = min(file_size - 1, int(hi))
                        if start > end or start >= file_size:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{file_size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        status = 206
                    except ValueError:
                        start, end, status = 0, file_size - 1, 200
                length = end - start + 1
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    with media_path.open("rb") as fh:
                        fh.seek(start)
                        left = length
                        while left > 0:
                            chunk = fh.read(min(65536, left))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return Handler


def _extract_video_browser(path: Path, size: tuple[int, int], fit: Fit, max_frames: int,
                           speed: float, max_fps: float | None, start_s: float,
                           max_duration_s: float | None,
                           zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> MediaClip:
    from .live import render

    w, h = size
    z, x, y = clamp_crop(zoom, cx, cy)
    token = secrets.token_hex(12)
    ctype = _VIDEO_MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{{margin:0;background:#000;overflow:hidden;}}
</style></head><body>
<video id="v" muted playsinline preload="auto" src="/{token}/media"></video>
<canvas id="c" width="{w}" height="{h}"></canvas>
<script>
const v = document.getElementById('v');
const c = document.getElementById('c');
const ctx = c.getContext('2d');
window.__ready = new Promise((resolve, reject) => {{
  v.addEventListener('loadeddata', () => resolve({{
    duration: Number.isFinite(v.duration) ? v.duration : 0,
    width: v.videoWidth || 0,
    height: v.videoHeight || 0
  }}), {{ once: true }});
  v.addEventListener('error', () => reject(new Error('video decode error')), {{ once: true }});
}});
window.__grab = async (t, fit, zoom, cx, cy) => {{
  if (!(Math.abs(v.currentTime - t) < 0.002 && v.readyState >= 2 && !v.seeking)) {{
    await new Promise((resolve, reject) => {{
      let frameCallback;
      function finish(error) {{
        clearTimeout(timer);
        if (frameCallback !== undefined) v.cancelVideoFrameCallback(frameCallback);
        v.removeEventListener('loadeddata', onFrame);
        v.removeEventListener('seeked', onSeeked);
        v.removeEventListener('error', onError);
        if (error) reject(error); else resolve();
      }}
      function onFrame() {{
        if (!v.seeking && v.readyState >= 2 && Math.abs(v.currentTime - t) < 0.002) finish();
      }}
      function onSeeked() {{
        // Paused videos need not submit another compositor frame if this frame is already decoded.
        if (v.readyState >= 2) return onFrame();
        v.addEventListener('loadeddata', onFrame);
        frameCallback = v.requestVideoFrameCallback?.(onFrame);
      }}
      const onError = () => finish(new Error(`seek failed at ${{t}} s`));
      const timer = setTimeout(() => finish(new Error(`seek timed out at ${{t}} s`)), 4000);
      v.addEventListener('seeked', onSeeked);
      v.addEventListener('error', onError);
      try {{ v.currentTime = t; }} catch (error) {{ finish(error); }}
    }});
  }}
  ctx.fillStyle = '#000';
  ctx.fillRect(0, 0, c.width, c.height);
  const vw = v.videoWidth || c.width, vh = v.videoHeight || c.height;
  if (fit === 'contain') {{
    const scale = Math.min(c.width / vw, c.height / vh);
    const dw = vw * scale, dh = vh * scale;
    ctx.drawImage(v, (c.width - dw) / 2, (c.height - dh) / 2, dw, dh);
  }} else {{
    const scale = Math.max(c.width / vw, c.height / vh) * (zoom || 1);
    const dw = vw * scale, dh = vh * scale;
    ctx.drawImage(v, -(dw - c.width) * (cx ?? 0.5), -(dh - c.height) * (cy ?? 0.5), dw, dh);
  }}
  return c.toDataURL('image/png').split(',')[1];
}};
</script></body></html>""".encode("utf-8")

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        _make_media_http_handler(token, path, html, ctype),
    )
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="neos75-media-http", daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with contextlib.closing(render.launch(["--autoplay-policy=no-user-gesture-required"])) as browser:
            page = browser.new_page(w, h)
            page.goto(f"http://127.0.0.1:{port}/{token}/extract.html", timeout=20, allow_pending=True)
            try:
                meta = page.evaluate("() => window.__ready", timeout=20)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(
                    f"当前系统浏览器无法解码视频 {path.name}（{path.suffix.lower()}），请转换为 MP4 / WebM / GIF 或安装 ffmpeg 后重试"
                ) from exc
            duration = float(meta.get("duration") or 0.0) if isinstance(meta, dict) else 0.0
            if duration <= 0 or not meta.get("width"):
                raise ValueError(f"无法读取视频 {path.name} 的画面或时长，请确认文件未损坏")
            effective_start = start_s if 0 <= start_s < duration else 0.0
            clip_s, n_frames, frame_delay_ms, clipped = _compute_video_schedule(
                duration, effective_start, max_duration_s, max_frames, speed, max_fps)
            max_t = max(0.0, duration - 0.015)
            frames: list[Image.Image] = []
            for i in range(n_frames):
                t = min(max_t, effective_start + (i + 0.5) * clip_s / n_frames)
                try:
                    b64 = page.evaluate("args => window.__grab(args[0], args[1], args[2], args[3], args[4])",
                                        [t, fit, z, x, y], timeout=15)
                except Exception as exc:
                    raise ValueError(f"提取视频第 {i + 1} 帧（{t:.3f} 秒）失败：{exc}") from exc
                if not isinstance(b64, str) or not b64:
                    raise ValueError(f"提取视频第 {i + 1} 帧失败")
                img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
                frames.append(img)
            return MediaClip(
                frames=frames,
                durations_ms=[frame_delay_ms] * len(frames) if len(frames) >= 2 else [0],
                kind="video" if len(frames) >= 2 else "static",
                source_frames=len(frames),
                source_duration_ms=int(round(duration * 1000)),
                clipped=clipped,
                extractor="browser",
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _load_svg_media(path: Path, size: tuple[int, int], fit: Fit,
                    zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> MediaClip:
    from .live import render

    w, h = size
    z, x, y = clamp_crop(zoom, cx, cy)
    token = secrets.token_hex(12)
    obj_fit = "contain" if fit == "contain" else "cover"
    extra_css = (
        f"object-position:{x * 100:.4f}% {y * 100:.4f}%;"
        + (f"transform:scale({z:.6f});transform-origin:{x * 100:.4f}% {y * 100:.4f}%;" if z > 1.0 else "")
        if obj_fit == "cover" else ""
    )
    html = (
        f"<!doctype html><html><head><meta charset='utf-8'><style>"
        f"html,body{{margin:0;width:{w}px;height:{h}px;overflow:hidden;background:#000;}}"
        f"img{{width:100%;height:100%;object-fit:{obj_fit};display:block;{extra_css}}}"
        f"</style></head><body><img src='/{token}/media'></body></html>"
    ).encode("utf-8")
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        _make_media_http_handler(token, path, html, "image/svg+xml"),
    )
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="neos75-svg-http", daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with contextlib.closing(render.launch()) as browser:
            page = browser.new_page(w, h)
            page.goto(f"http://127.0.0.1:{port}/{token}/extract.html", timeout=15)
            img = render.screenshot_image(page)
        return MediaClip(
            frames=[img],
            durations_ms=[0],
            kind="static",
            source_frames=1,
            source_duration_ms=0,
            clipped=False,
            extractor="browser",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def load_media(path: str | os.PathLike, *, size: tuple[int, int] | None = None, fit: Fit = "cover",
               max_frames: int = c.STOCK_GIF_MAX_FRAMES, speed: float = 1.0,
               max_fps: float | None = None, start_s: float = 0.0,
               max_duration_s: float | None = 15.0,
               zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> MediaClip:
    """Decode an image, animated image (GIF/WebP/APNG/TIFF), SVG, or video into RGB frames."""
    p_path = Path(path).expanduser()
    if not p_path.is_file():
        raise FileNotFoundError(f"找不到媒体文件：{p_path}")
    if speed <= 0 or speed > 8:
        raise ValueError(f"播放倍速必须在 0..8 之间，当前为 {speed}")
    if max_frames < 1:
        raise ValueError(f"max_frames 必须 >= 1，当前为 {max_frames}")
    z, x, y = clamp_crop(zoom, cx, cy)
    suffix = p_path.suffix.lower()
    if suffix in VIDEO_EXTS:
        target = size or c.STOCK_IMAGE_SIZE
        if shutil.which("ffmpeg"):
            try:
                return _extract_video_ffmpeg(
                    p_path, target, fit, max_frames, speed, max_fps, start_s, max_duration_s, z, x, y)
            except (FileNotFoundError, OSError):
                pass
        return _extract_video_browser(
            p_path, target, fit, max_frames, speed, max_fps, start_s, max_duration_s, z, x, y)
    if suffix in SVG_EXTS:
        return _load_svg_media(p_path, size or c.STOCK_IMAGE_SIZE, fit, z, x, y)
    return _load_pillow_media(p_path, size, fit, max_frames, speed, max_fps, z, x, y)


def _durations_to_10ms(durations_ms: Sequence[int]) -> list[int]:
    unit = c.STOCK_GIF_DELAY_UNIT_MS
    return [max(1, min(c.STOCK_GIF_MAX_DELAY_UNITS, int(round(d / unit)))) for d in durations_ms]


def _encode_animation_jpegs(frames: Sequence[Image.Image], quality: int) -> list[bytes]:
    return [
        encode_jpeg(frame, quality=quality, subsampling="4:2:0",
                    max_bytes=c.STOCK_GIF_MAX_FRAME_BYTES, optimize=True)
        for frame in frames
    ]


def prepare_stock_media(path: str | os.PathLike, *, size: tuple[int, int] = c.STOCK_IMAGE_SIZE,
                        fit: Fit = "cover", quality: int = 85,
                        max_frames: int = c.STOCK_GIF_MAX_FRAMES, speed: float = 1.0,
                        max_fps: float | None = None, start_s: float = 0.0,
                        max_duration_s: float | None = 15.0, image_space: int | None = None,
                        gif_space: int | None = None, require_animated: bool = False,
                        zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> StockMediaPayload:
    """Decode any supported media file and package it for stock Page 5 (`B0` static or `FC` animated)."""
    if size[0] <= 0 or size[1] <= 0 or size[0] % 2 or size[1] % 2:
        raise ValueError(f"目标尺寸必须为正偶数，当前为 {size[0]}x{size[1]}")
    clamped_frames = max(c.STOCK_GIF_MIN_FRAMES, min(int(max_frames), c.STOCK_GIF_MAX_FRAMES))
    clip = load_media(
        path, size=size, fit=fit, max_frames=clamped_frames,
        speed=speed, max_fps=max_fps, start_s=start_s, max_duration_s=max_duration_s,
        zoom=zoom, cx=cx, cy=cy,
    )
    if len(clip.frames) == 1:
        if require_animated:
            raise ValueError("该文件只有 1 帧（静态图），请使用静态壁纸或换一张多帧动图/视频")
        space_budget = image_space - c.JPEG_STREAM_HEADER_SIZE if image_space else None
        # Both stock Sep 2026 and Nov 2026 static UB loaders reject JPEG payloads > 0x2A304 (172,804 B).
        budget = min(space_budget, c.STOCK_GIF_MAX_FRAME_BYTES) if space_budget else c.STOCK_GIF_MAX_FRAME_BYTES
        jpeg = encode_jpeg(clip.frames[0], quality=quality, subsampling="4:2:0", max_bytes=budget, optimize=True)
        stream = p.build_jpeg_stream(jpeg, *size)
        return StockMediaPayload(
            stream_type=c.STREAM_WALLPAPER,
            stream=stream,
            kind="static",
            frames=1,
            width=size[0],
            height=size[1],
            duration_ms=0,
            quality=quality,
            total_bytes=len(stream),
            source_frames=clip.source_frames,
            source_duration_ms=clip.source_duration_ms,
            clipped=False,
            extractor=clip.extractor,
        )

    frames = list(clip.frames)
    durations = list(clip.durations_ms)
    qualities = [quality, *(q for q in _QUALITY_LADDER if q < quality)]
    used_quality = quality
    stream: bytes | None = None
    delays_10ms: list[int] = []

    while True:
        delays_10ms = _durations_to_10ms(durations)
        for q in qualities:
            try:
                jpegs = _encode_animation_jpegs(frames, q)
            except ValueError:
                continue
            candidate = p.build_gif_stream(jpegs, delays_10ms, size[0], size[1])
            if gif_space is None or gif_space <= 0 or len(candidate) <= gif_space:
                stream = candidate
                used_quality = q
                break
        if stream is not None:
            break
        if len(frames) <= c.STOCK_GIF_MIN_FRAMES:
            raise ValueError(
                f"压缩到最低画质与最少帧数后仍超出键盘动图分区容量（{gif_space} 字节）"
            )
        next_count = max(c.STOCK_GIF_MIN_FRAMES, int(len(frames) * 0.75))
        if next_count == len(frames):
            next_count = len(frames) - 1
        frames, durations = _subsample_frames(frames, durations, next_count)

    return StockMediaPayload(
        stream_type=c.STREAM_GIF,
        stream=stream,
        kind=clip.kind,
        frames=len(frames),
        width=size[0],
        height=size[1],
        duration_ms=sum(d * c.STOCK_GIF_DELAY_UNIT_MS for d in delays_10ms),
        quality=used_quality,
        total_bytes=len(stream),
        source_frames=clip.source_frames,
        source_duration_ms=clip.source_duration_ms,
        clipped=clip.clipped,
        extractor=clip.extractor,
    )
