"""Apple Music player identifiers and read-only access to recent macOS lyrics responses."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unicodedata import normalize

from ._provider_util import finite_float


def is_apple_music(app: str, source: str = "") -> bool:
    # MediaRemote may localize the display name. Windows uses the package AUMID or executable.
    name = app.strip().casefold().replace("\\", "/").rsplit("/", 1)[-1]
    return (source.casefold() == "com.apple.music"
            or name in {"apple music", "applemusic", "applemusic.exe", "com.apple.music", "appleinc.applemusic"}
            or name.startswith("appleinc.applemusic_"))


def smtc_artist_album(artist: str, album: str) -> tuple[str, str]:
    """Some Windows releases put 'Artist — Album' in Artist and leave AlbumTitle empty."""
    artist, album = artist.strip(), album.strip()
    parts = re.split(r"\s+[—–]\s+", artist, maxsplit=1)
    if len(parts) == 2 and (not album or album.casefold() == parts[1].casefold()):
        return parts[0], album or parts[1]
    return artist, album


def _key(value: str) -> str:
    return " ".join(normalize("NFC", value).casefold().split()) if isinstance(value, str) else ""


def _cached_responses(root: Path) -> Iterator[bytes]:
    import sqlite3

    database = root / "Cache.db"
    # Restrict reads to lyrics responses. Treat eviction, schema changes and a busy DB as misses.
    limit = 1024 * 1024
    query = """
        SELECT d.isDataOnFS, d.receiver_data FROM cfurl_cache_response r
        JOIN cfurl_cache_receiver_data d USING(entry_ID)
        WHERE r.request_key LIKE '%syllable-lyrics%' AND length(d.receiver_data) BETWEEN 1 AND ?
        ORDER BY r.time_stamp DESC LIMIT 16
    """
    try:
        if not database.is_file():
            return
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            rows = db.execute(query, (limit,)).fetchall()
    except (sqlite3.Error, OSError):
        return
    for on_disk, data in rows:
        if isinstance(data, str):
            data = data.encode()
        if not isinstance(data, bytes):
            continue
        if on_disk:
            if not re.fullmatch(rb"[a-zA-Z0-9_-]{1,128}", data):
                continue
            path = root / "fsCachedData" / data.decode("ascii")
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                with path.open("rb") as stream:
                    data = stream.read(limit + 1)
            except OSError:
                continue
        if len(data) <= limit:
            yield data


def cached_ttml(root: Path, title: str, artist: str, album: str, duration: int) -> Iterator[str]:
    """Match the catalog track, never just the most recently cached song."""
    if not artist.strip() or not (album or duration):
        return
    for raw in _cached_responses(root):
        try:
            for song in json.loads(raw)["data"]:
                attrs = song["attributes"]
                if _key(attrs["name"]) != _key(title) or _key(attrs["artistName"]) != _key(artist):
                    continue
                if album and _key(attrs.get("albumName")) != _key(album):
                    continue
                if duration and abs((finite_float(attrs.get("durationInMillis")) or 0) / 1000 - duration) > 2:
                    continue
                lyrics = song["relationships"]["syllable-lyrics"]["data"][0]["attributes"]
                value = lyrics.get("ttmlLocalizations") or lyrics.get("ttml")
                if isinstance(value, str) and value.lstrip().startswith("{"):
                    value = json.loads(value)
                if isinstance(value, dict):
                    for lang in sorted(value, key=lambda k: not k.lower().startswith("zh")):
                        if isinstance(value[lang], str):
                            yield value[lang]
                elif isinstance(value, str):
                    yield value
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OverflowError):
            continue
