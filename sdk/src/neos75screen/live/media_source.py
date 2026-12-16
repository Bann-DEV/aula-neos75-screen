"""Native PC-RAM playback for pages declaring `<body data-native-media="raster">`.

When an opted-in widget points to a local raster image or animated image (GIF, animated WebP,
APNG/PNG, multi-page TIFF, JPEG, BMP, ...), this module decodes and composites its 480x360 frames
once in PC RAM (matching `neos_media.html`'s layout: official left strip + 320x320 box or 480x360
full screen, plus the Page N pill).

The widget runner drives frames directly from RAM at the animation's exact timing—no headless Chrome
tab is opened for the page, late frames are skipped cleanly without ghosting (the sender diffs
against the frame actually shown on screen), and encoded JPEG tiles are cached across loop replays.
"""
from __future__ import annotations

import io
import itertools
import os
import re
from pathlib import Path
from urllib.parse import parse_qsl

from PIL import Image, ImageDraw, ImageFont

from .. import constants as c
from .. import media
from . import library

_GEN = itertools.count(1)
_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_STRIP_RECT = (19, 18, 82, 321)      # .strip in design/neos/neos.css
_BOX_STRIP = (140, 20, 320, 320)     # stock Page 5 picture slot
_BOX_FULL = (0, 0, 480, 360)
_PILL_POS = (21, 20)
_PILL_HEIGHT = 25
_PILL_MIN_W = 80
_DEFAULT_LIVE_FPS = 20.0
_MAX_LIVE_FRAMES = c.STOCK_GIF_MAX_FRAMES  # 256 frames (~130 MB upper bound at 480x360 RGB)

_STRIP_CACHE: tuple[Path, tuple[int, int] | None, Image.Image | None] | None = None
_FONT_CACHE: ImageFont.ImageFont | ImageFont.FreeTypeFont | None = None


def _parse_query(query: str) -> dict[str, str]:
    return {k: v for k, v in parse_qsl(query, keep_blank_values=True)}


def resolve_local_src(widget: library.Widget) -> Path | None:
    """Opt in to the fixed raster template only when the page declares it and the file exists."""
    if not widget.query:
        return None
    opts = _parse_query(widget.query)
    raw = (opts.get("src") or "").strip()
    if not raw or _URL_RE.match(raw) or library.page_attributes(widget.path).get("data-native-media") != "raster":
        return None
    try:
        path = Path(raw).expanduser()
        if media.is_raster_path(path) and path.is_file():
            return path
    except (ValueError, RuntimeError, OSError):
        return None
    return None


def _load_strip_image() -> Image.Image | None:
    global _STRIP_CACHE
    path = library.ROOT / "design" / "official" / "jpg" / "page5_bg.jpg"
    stamp = _file_stamp(path)
    cached = _STRIP_CACHE
    if cached is not None and cached[:2] == (path, stamp):
        return cached[2]
    img: Image.Image | None = None
    if stamp is not None:
        try:
            with Image.open(path) as raw:
                img = raw.convert("RGB").resize((_STRIP_RECT[2], _STRIP_RECT[3]), Image.Resampling.LANCZOS)
        except OSError:
            img = None
    _STRIP_CACHE = (path, stamp, img)
    return img


def _load_pill_font() -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    global _FONT_CACHE
    if _FONT_CACHE is not None:
        return _FONT_CACHE
    candidates: list[Path] = []
    vendor_fonts = library.ROOT / "design" / "vendor"
    if vendor_fonts.is_dir():
        for pattern in ("*.ttf", "*.otf"):
            candidates.extend(sorted(vendor_fonts.glob(pattern))[:4])
    if os.name == "nt":
        win_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        candidates += [win_dir / "segoeui.ttf", win_dir / "msyh.ttc", win_dir / "arial.ttf"]
    else:
        candidates += [
            Path("/System/Library/Fonts/SFNS.ttf"),
            Path("/System/Library/Fonts/Helvetica.ttc"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
    for candidate in candidates:
        if candidate.is_file():
            try:
                _FONT_CACHE = ImageFont.truetype(str(candidate), 14)
                return _FONT_CACHE
            except OSError:
                continue
    _FONT_CACHE = ImageFont.load_default()
    return _FONT_CACHE


def _draw_pill(canvas: Image.Image, label: str) -> None:
    """Draw the Néos page number pill matching `.page-pill` in `design/neos/neos.css`."""
    if not label:
        return
    draw = ImageDraw.Draw(canvas)
    font = _load_pill_font()
    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    w = max(_PILL_MIN_W, tw + 28)
    h = _PILL_HEIGHT
    x0, y0 = _PILL_POS
    x1, y1 = x0 + w - 1, y0 + h - 1
    draw.rounded_rectangle((x0, y0, x1, y1), radius=h // 2, fill=(0x13, 0x14, 0x19), outline=(0x3A, 0x3A, 0x3D), width=1)
    tx = x0 + (w - tw) // 2 - bbox[0]
    ty = y0 + (h - th) // 2 - bbox[1]
    draw.text((tx, ty), label, fill=(0xE8, 0xE8, 0xE8), font=font)


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


class MediaSource:
    """Pre-decoded 480x360 PC-RAM frame sequence for one raster widget."""

    def __init__(self, widget: library.Widget, src_path: Path) -> None:
        self.widget = widget
        self.src_path = src_path
        opts = _parse_query(widget.query)
        self.full = opts.get("full") == "1"
        self.fit = "contain" if opts.get("fit") == "contain" else "cover"
        try:
            self.speed = min(4.0, max(0.25, float(opts.get("speed") or "1")))
        except ValueError:
            self.speed = 1.0
        try:
            self.max_fps = min(30.0, max(1.0, float(opts.get("fps") or _DEFAULT_LIVE_FPS)))
        except ValueError:
            self.max_fps = _DEFAULT_LIVE_FPS
        try:
            self.zoom = min(8.0, max(1.0, float(opts.get("zoom") or "1")))
        except ValueError:
            self.zoom = 1.0
        try:
            self.cx = min(1.0, max(0.0, float(opts.get("cx") if opts.get("cx") not in (None, "") else "0.5")))
        except ValueError:
            self.cx = 0.5
        try:
            self.cy = min(1.0, max(0.0, float(opts.get("cy") if opts.get("cy") not in (None, "") else "0.5")))
        except ValueError:
            self.cy = 0.5
        self.show_pill = opts.get("pill") != "0"

        self._stamp: tuple[int, int] | None = None
        self._gen: int = 0
        self._base_frames: list[Image.Image] = []
        self._frames: list[Image.Image] = []
        self._durations_s: list[float] = []
        self._label: str | None = None
        self._cursor: int = 0
        self._due: float | None = None
        self.kind: str = "static"
        self.reload()

    def reload(self) -> None:
        box = _BOX_FULL if self.full else _BOX_STRIP
        clip = media.load_media(
            self.src_path,
            size=(box[2], box[3]),
            fit=self.fit,  # type: ignore[arg-type]
            max_frames=_MAX_LIVE_FRAMES,
            speed=self.speed,
            max_fps=self.max_fps,
            zoom=self.zoom,
            cx=self.cx,
            cy=self.cy,
        )
        backdrop = Image.new("RGB", c.PANEL_SIZE, (0, 0, 0))
        if not self.full:
            strip = _load_strip_image()
            if strip is not None:
                backdrop.paste(strip, (_STRIP_RECT[0], _STRIP_RECT[1]))
        base: list[Image.Image] = []
        for frame in clip.frames:
            if self.full and frame.size == c.PANEL_SIZE:
                canvas = frame.copy()
            else:
                canvas = backdrop.copy()
                canvas.paste(frame, (box[0], box[1]))
            base.append(canvas)
        self._base_frames = base
        self._frames = base
        self._durations_s = [max(0.01, d / 1000.0) for d in clip.durations_ms]
        self.kind = clip.kind
        self._stamp = _file_stamp(self.src_path)
        self._gen = next(_GEN)
        self._tag_frames(self._base_frames)
        self._label = None
        self._cursor = 0
        self._due = None

    def _tag_frames(self, frames: list[Image.Image]) -> None:
        for i, img in enumerate(frames):
            img.info["neos_media_key"] = (self._gen, i)

    @property
    def animated(self) -> bool:
        return len(self._base_frames) >= 2

    def file_changed(self) -> bool:
        stamp = _file_stamp(self.src_path)
        return stamp is not None and stamp != self._stamp

    def reset_clock(self) -> None:
        self._due = None

    def _ensure_label(self, label: str | None) -> None:
        wanted = label if self.show_pill else None
        if wanted == self._label and self._frames:
            return
        self._label = wanted
        if not wanted:
            self._frames = self._base_frames
        else:
            stamped: list[Image.Image] = []
            for base in self._base_frames:
                copy = base.copy()
                _draw_pill(copy, wanted)
                stamped.append(copy)
            self._frames = stamped
        self._gen = next(_GEN)
        self._tag_frames(self._frames)

    def preview_frame(self, label: str | None = None) -> tuple[Image.Image, tuple[int, int]]:
        self._ensure_label(label)
        return self._frames[0], (self._gen, 0)

    def preview_png(self, label: str | None = None) -> bytes:
        img, _ = self.preview_frame(label)
        buf = io.BytesIO()
        img.save(buf, "PNG", compress_level=6)
        return buf.getvalue()

    def current(self, now: float, label: str | None = None) -> tuple[Image.Image, tuple[int, int], float]:
        """Return `(frame, frame_key, wait_s)` at monotonic timestamp `now`, skipping late frames cleanly."""
        self._ensure_label(label)
        n = len(self._frames)
        if n <= 1:
            return self._frames[0], (self._gen, 0), 1.0
        if self._due is None:
            self._due = now + self._durations_s[self._cursor]
            return self._frames[self._cursor], (self._gen, self._cursor), max(0.0, self._due - now)
        if now >= self._due:
            # Advance across elapsed frame durations; if we fell far behind (e.g. page was hidden), resync cleanly.
            total_cycle = sum(self._durations_s)
            if total_cycle > 0 and now - self._due > total_cycle * 2:
                self._due = now
            steps = 0
            while now >= self._due and steps < n:
                self._cursor = (self._cursor + 1) % n
                self._due += self._durations_s[self._cursor]
                steps += 1
            if now >= self._due:
                self._due = now + self._durations_s[self._cursor]
        return self._frames[self._cursor], (self._gen, self._cursor), max(0.005, self._due - now)
