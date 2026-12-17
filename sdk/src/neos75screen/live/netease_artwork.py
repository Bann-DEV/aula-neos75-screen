"""NetEase Cloud Music covers: match the macOS disk cache or use the Windows album image."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from functools import partial
from heapq import nlargest
from http.client import HTTPSConnection
import os
from pathlib import Path
import re

from PIL import Image

from ._artwork import ARTWORK_MAX_DIM, MAX_ARTWORK_RAW_BYTES, NormalizedArtwork, color_sample, same_composition
from .artwork_sources import ArtworkRequest

# Older records use http. Rebuild the request over HTTPS using only an album host and path.
_ALBUM_IMAGE = re.compile(
    r"https?://(p[0-9]{1,2}c?\.music\.126\.net)(/[A-Za-z0-9_-]{8,64}={0,2}/[0-9]{1,24}\.(?:jpg|jpeg|png|webp))"
    r"(?:\?[^#\s]*)?"
)


def netease_artwork(row: dict, original: NormalizedArtwork | None) -> ArtworkRequest | None:
    if row.get("source") == "com.netease.163music" and original:
        return ArtworkRequest("netease:local:" + original.artwork_id, partial(_local_cover, original))
    if row.get("source") == "smtc":
        match = _ALBUM_IMAGE.fullmatch(row.get("_netease_album_image", ""))
        if match:
            host, path = match.groups()
            return ArtworkRequest("netease:album:" + path, partial(_download, host, path))
    return None


def _download(host: str, path: str) -> bytes | None:
    # One direct HTTPS request for an image, no cookies, account info or player metadata.
    with closing(HTTPSConnection(host, timeout=3)) as connection:
        connection.request("GET", f"{path}?param={ARTWORK_MAX_DIM}y{ARTWORK_MAX_DIM}")
        with connection.getresponse() as response:
            if response.status != 200 or response.headers.get_content_maintype() != "image":
                return None
            if response.length is not None and response.length > MAX_ARTWORK_RAW_BYTES:
                return None
            raw = response.read(MAX_ARTWORK_RAW_BYTES + 1)
            return raw if len(raw) <= MAX_ARTWORK_RAW_BYTES else None


def _image_files(directory: Path) -> Iterator[tuple[int, Path]]:
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name.startswith(".") or Path(entry.name).suffix.lower() not in ("", ".jpg", ".jpeg", ".png", ".webp"):
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    if 0 < info.st_size <= MAX_ARTWORK_RAW_BYTES:
                        yield info.st_mtime_ns, Path(entry.path)
            except OSError:  # The player can evict a file while we are enumerating it.
                continue


def _local_cover(original: NormalizedArtwork) -> bytes | None:
    library = Path.home() / "Library"
    directories = (library / "Caches/com.netease.163music/fsCachedData",
                   library / "Application Support/com.netease.163music/Caches/orpheus_cache")
    best = None
    edge = original.short_side
    for directory in directories:
        try:
            recent = nlargest(40, _image_files(directory))
        except OSError:
            continue
        for _, path in recent:
            try:
                with path.open("rb") as f, Image.open(f, formats=("JPEG", "PNG", "WEBP")) as image:
                    side = image.width
                    if image.height != side or not edge < side <= 4096:
                        continue
                    # Decode a reduced JPEG for comparison. Only a match gets a full decode.
                    image.draft("RGB", (64, 64))
                    sample = color_sample(image)
                    # Compare the entire composition, not just the palette or the newest file.
                    if not same_composition(original.sample, sample):
                        continue
                    f.seek(0)
                    raw = f.read(MAX_ARTWORK_RAW_BYTES + 1)
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
            if 0 < len(raw) <= MAX_ARTWORK_RAW_BYTES:
                best, edge = raw, side
                if edge >= ARTWORK_MAX_DIM:
                    return best
    return best
