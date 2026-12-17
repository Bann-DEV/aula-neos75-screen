"""Album artwork normalization and accent color extraction for live music widgets.

Incoming cover art from Windows SMTC, macOS MediaRemote / Apple Music, or external HTTP pushes
can be large (1–3 MB uncompressed PNG/TIFF), transparent, or non-square. This module normalizes
any raster payload once per unique content hash into:
  - a 480px-max RGB JPEG `data:image/jpeg;base64,...` (pure RAM, no temp files),
  - a short content hash `artwork_id` for incremental per-tab delivery, and
  - a restrained dominant accent hex color `artwork_color` for ambient glow and cassette theme sync.
"""
from __future__ import annotations

import base64
import colorsys
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import io
import re
import threading

from PIL import Image

MAX_ARTWORK_RAW_BYTES = 4 * 1024 * 1024
MAX_ARTWORK_PIXELS = 40_000_000
ARTWORK_MAX_DIM = 480
ARTWORK_JPEG_QUALITY = 92
DEFAULT_ACCENT = "#a8b0ba"

_DATA_URL_RE = re.compile(r"^data:(image/(?:jpeg|jpg|png|webp|gif|bmp|tiff));base64,(.+)$", re.I | re.S)
_CACHE_MAX = 16
_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[bytes, bool], NormalizedArtwork] = OrderedDict()


@dataclass(frozen=True)
class NormalizedArtwork:
    artwork_id: str
    data_url: str
    color: str
    short_side: int
    sample: bytes


def color_sample(image: Image.Image) -> bytes:
    """A 16×16 RGB sample shared by accent extraction and local artwork matching."""
    return image.resize((16, 16), Image.Resampling.BILINEAR).convert("RGB").tobytes()


def same_composition(a: bytes, b: bytes) -> bool:
    """Allow small resampling and JPEG differences across the full 16×16 RGB grid."""
    return sum((x - y) ** 2 for x, y in zip(a, b)) <= 8 ** 2 * len(a)


def extract_accent_color(image: Image.Image) -> str:
    return _accent(color_sample(image))


def _accent(pixels: bytes) -> str:
    """Pick a restrained, hardware-friendly dominant accent hex color from an RGB image.

    Uses 12 hue buckets (30 deg each) over a 16x16 downsampled grid so single-pixel sparkles
    cannot hijack the result. Monochrome or near-neutral covers fall back to cool metallic silver.
    """
    buckets: list[list[float]] = [[0.0, 0.0, 0.0, 0.0] for _ in range(12)]  # weight, r, g, b
    total_chromatic = 0.0

    for i in range(0, len(pixels), 3):
        rf, gf, bf = pixels[i] / 255.0, pixels[i + 1] / 255.0, pixels[i + 2] / 255.0
        h, l, s = colorsys.rgb_to_hls(rf, gf, bf)
        if l < 0.14 or l > 0.88 or s < 0.18:
            continue
        weight = s * (1.0 - abs(l - 0.50) * 0.9)
        if weight <= 0.0:
            continue
        idx = int(h * 12.0) % 12
        bucket = buckets[idx]
        bucket[0] += weight
        bucket[1] += rf * weight
        bucket[2] += gf * weight
        bucket[3] += bf * weight
        total_chromatic += weight

    # Require enough chromatic coverage so B&W artwork with a tiny corner badge stays neutral silver.
    if total_chromatic < 2.2:
        return DEFAULT_ACCENT

    best = max(buckets, key=lambda item: item[0])
    w = best[0]
    if w <= 0.0:
        return DEFAULT_ACCENT

    rf, gf, bf = best[1] / w, best[2] / w, best[3] / w
    h, l, s = colorsys.rgb_to_hls(rf, gf, bf)
    # Keep accents luminous on dark OLED/IPS backgrounds yet tasteful on warm cassette plastic.
    l = min(0.66, max(0.40, l))
    s = min(0.76, max(0.30, s))
    rr, gg, bb = colorsys.hls_to_rgb(h, l, s)
    return f"#{round(rr * 255):02x}{round(gg * 255):02x}{round(bb * 255):02x}"


def _prepare_rgb(image: Image.Image) -> Image.Image:
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (0, 0, 0))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return image.convert("RGB")


def normalize_artwork_bytes(raw: bytes, *, helper_jpeg: bool = False) -> NormalizedArtwork | None:
    """Decode, clamp, downscale, JPEG-encode, and extract accent color from raw raster bytes."""
    if not raw or len(raw) > MAX_ARTWORK_RAW_BYTES:
        return None
    digest = (hashlib.sha256(raw).digest(), helper_jpeg)
    with _CACHE_LOCK:
        cached = _CACHE.get(digest)
        if cached is not None:
            _CACHE.move_to_end(digest)
            return cached

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            if opened.width <= 0 or opened.height <= 0 or opened.width * opened.height > MAX_ARTWORK_PIXELS:
                return None
            # Only the bundled helper already emits a flattened, size-limited JPEG.
            # External pushes and cached files always go through our encoder.
            passthrough = (helper_jpeg and opened.format == "JPEG" and opened.mode == "RGB"
                           and max(opened.size) <= ARTWORK_MAX_DIM)
            opened.load()
            rgb = _prepare_rgb(opened)
    except Exception:  # noqa: BLE001 - corrupt or unsupported image bytes
        return None

    if max(rgb.width, rgb.height) > ARTWORK_MAX_DIM:
        rgb.thumbnail((ARTWORK_MAX_DIM, ARTWORK_MAX_DIM), Image.Resampling.LANCZOS)

    sample = color_sample(rgb)
    jpeg = raw
    if not passthrough:
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=ARTWORK_JPEG_QUALITY, optimize=True)
        jpeg = buf.getvalue()
    art_id = hashlib.sha256(jpeg).hexdigest()[:12]
    data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
    result = NormalizedArtwork(art_id, data_url, _accent(sample), min(rgb.size), sample)

    with _CACHE_LOCK:
        _CACHE[digest] = result
        _CACHE.move_to_end(digest)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    return result


def normalize_artwork_b64(encoded: str, *, helper_jpeg: bool = False) -> NormalizedArtwork | None:
    """Decode either bare base64 image bytes or a `data:image/...;base64,...` URI."""
    text = (encoded or "").strip()
    if not text:
        return None
    if text.startswith("data:"):
        m = _DATA_URL_RE.match(text)
        if not m:
            return None
        payload = m.group(2)
    else:
        if "://" in text[:32]:
            return None
        payload = text
    # Upper-bound base64 length before decoding to avoid unnecessary allocation.
    if len(payload) > (MAX_ARTWORK_RAW_BYTES * 4 // 3) + 128:
        return None
    try:
        raw = base64.b64decode(payload, validate=False)
    except ValueError:
        return None
    return normalize_artwork_bytes(raw, helper_jpeg=helper_jpeg)


def normalize_external_artwork(value: object) -> NormalizedArtwork | None:
    """Strict validator for external `/api/media/now-playing` artwork inputs."""
    if not isinstance(value, str):
        raise ValueError("artwork 必须是 data:image/...;base64,... 字符串")
    text = value.strip()
    if not text:
        return None
    if not _DATA_URL_RE.match(text):
        raise ValueError("artwork 必须是有效的 data:image/...;base64,... 图片数据")
    if len(text) > (MAX_ARTWORK_RAW_BYTES * 4 // 3) + 256:
        raise ValueError("artwork 图片过大（上限 4 MB）")
    art = normalize_artwork_b64(text)
    if art is None:
        raise ValueError("artwork 图片无法解码")
    return art
