"""Generalized playback history feed provider (`media_history`).

Records recently played tracks and cover thumbnails across page switches and service restarts
for any built-in or authorized custom page declaring `<body data-feeds="media_history">`.
"""
from __future__ import annotations

import base64
import copy
import io
import re
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from PIL import Image

from ._artwork import normalize_artwork_b64, same_composition
from ._provider_util import finite_float as _finite_float, parse_int, read_json_file, remove_file_quiet, write_json_atomic
from .capabilities import FeedProvider
from .feeds import FeedHub

STORAGE_VERSION = 1
STORAGE_FILENAME = "media_history.json"

DEFAULT_MAX_ITEMS = 8
MIN_MAX_ITEMS = 1
MAX_MAX_ITEMS = 16

DEFAULT_TTL_HOURS = 168
MIN_TTL_HOURS = 0
MAX_TTL_HOURS = 720

MAX_ARTWORK_BYTES = 128 * 1024
MAX_ARTWORK_INPUT_BYTES = 4 * 1024 * 1024
THUMB_MAX_DIM = 240
THUMB_JPEG_QUALITY = 82

MAX_TITLE_CHARS = 240
MAX_TEXT_CHARS = 240
MAX_APP_CHARS = 120
MAX_ARTWORK_ID_CHARS = 128
MAX_COLOR_CHARS = 32

_CTRL_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")
_DATA_IMAGE_RE = re.compile(r"^data:image/[a-z0-9.+-]+(?:;[a-z0-9=+.-]+)*,", re.I)
_DATA_BASE64_RE = re.compile(r"^data:image/[a-z0-9.+-]+;base64,(.+)$", re.I | re.S)
_IMAGE_FIELDS = ("artwork_id", "artwork", "artwork_color")
_COVER_FIELDS = ("cover_id", "source_artwork_id", *_IMAGE_FIELDS)
_CONTENT_FIELDS = ("key", "title", "artist", "album", "app", *_COVER_FIELDS)


def _clean_text(value: object, max_len: int) -> str:
    return _CTRL_RE.sub(" ", value).strip()[:max_len] if isinstance(value, str) else ""


def _track_key(app: str, title: str, artist: str, album: str) -> str:
    return "|".join(s.strip().lower() for s in (app, title, artist, album))


def _same_track_for_artwork_merge(existing: Mapping[str, Any], title: str, artist: str) -> bool:
    ex_title, in_title = str(existing.get("title") or "").strip().lower(), title.strip().lower()
    if not ex_title or not in_title:
        return True
    if ex_title != in_title:
        return False
    ex_artist, in_artist = str(existing.get("artist") or "").strip().lower(), artist.strip().lower()
    return not ex_artist or not in_artist or ex_artist == in_artist


def _match_cover(items: list[dict], incoming: dict) -> None:
    """Share the sharpest rendition without merging songs that use the same sleeve."""
    incoming["source_artwork_id"] = incoming["cover_id"] = incoming["artwork_id"]
    if not incoming["artwork"] or not incoming["artwork_id"]:
        return
    for other in items:
        if incoming["artwork_id"] == other["artwork_id"] and other["artwork"]:
            incoming["cover_id"] = other["cover_id"]
            return
    art = normalize_artwork_b64(incoming["artwork"], helper_jpeg=True)
    if art is None:
        return
    for other in items:
        if not other["artwork"] or not other["artwork_id"]:
            continue
        prev = normalize_artwork_b64(other["artwork"], helper_jpeg=True)
        if prev is None or not same_composition(art.sample, prev.sample):
            continue
        group = incoming["cover_id"] = other["cover_id"]
        if prev.short_side >= art.short_side:
            incoming.update((k, other[k]) for k in _IMAGE_FIELDS)
        else:
            for item in items:
                if item["cover_id"] == group:
                    item.update((k, incoming[k]) for k in _IMAGE_FIELDS)
        return


def _shrink_artwork_data_url(text: str) -> str:
    """Downscale an oversized valid raster data URL into a compact thumbnail; reject bogus strings."""
    match = _DATA_BASE64_RE.match(text)
    if not match:
        return ""
    try:
        raw = base64.b64decode(match.group(1), validate=False)
    except ValueError:
        return ""
    if not raw or len(raw) > MAX_ARTWORK_INPUT_BYTES:
        return ""
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            if opened.width <= 0 or opened.height <= 0:
                return ""
            opened.load()
            if opened.mode in ("RGBA", "LA") or (opened.mode == "P" and "transparency" in opened.info):
                rgba = opened.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, (0, 0, 0))
                rgb.paste(rgba, mask=rgba.getchannel("A"))
            else:
                rgb = opened.convert("RGB")
    except Exception:  # noqa: BLE001
        return ""

    if max(rgb.width, rgb.height) > THUMB_MAX_DIM:
        rgb.thumbnail((THUMB_MAX_DIM, THUMB_MAX_DIM), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=THUMB_JPEG_QUALITY, optimize=True)
    out = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    return out if len(out.encode("utf-8")) <= MAX_ARTWORK_BYTES else ""


def _clean_artwork(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or not _DATA_IMAGE_RE.match(text):
        return ""
    size = len(text.encode("utf-8"))
    if size <= MAX_ARTWORK_BYTES:
        return text
    return "" if size > MAX_ARTWORK_INPUT_BYTES else _shrink_artwork_data_url(text)


def _sanitize_stored_item(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    title = _clean_text(raw.get("title"), MAX_TITLE_CHARS)
    artist = _clean_text(raw.get("artist"), MAX_TEXT_CHARS)
    album = _clean_text(raw.get("album"), MAX_TEXT_CHARS)
    app = _clean_text(raw.get("app"), MAX_APP_CHARS)
    artwork_id = _clean_text(raw.get("artwork_id"), MAX_ARTWORK_ID_CHARS)
    played_at = _finite_float(raw.get("played_at"))
    if (not title and not artwork_id) or played_at is None:
        return None
    return {
        "key": _track_key(app, title, artist, album),
        "title": title,
        "artist": artist,
        "album": album,
        "app": app,
        "artwork_id": artwork_id,
        "artwork": _clean_artwork(raw.get("artwork")),
        "artwork_color": _clean_text(raw.get("artwork_color"), MAX_COLOR_CHARS),
        "played_at": round(played_at, 3),
    }


class MediaHistoryProvider(FeedProvider):
    """Publishes `media_history` (`{items: [...]}`) persisted across page switches and restarts."""

    name = "media_history"
    title = "播放历史"
    description = "记录最近播放的曲目与封面缩略图，跨页与重启后仍可保留。"
    topic_prefix = "media_history"
    exact_topic = True
    opt_in = False
    privacy_sensitive = True

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        wall: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log)
        self._wall = wall
        self._io_lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._dirty = False
        self._last_active_key: str | None = None

        loaded = self._load_from_disk()
        with self._lock:
            self._items = loaded
            self._prune_locked(self._wall())
            enabled = self._is_enabled_locked()
            self._recompute_state_locked()
            snapshot = copy.deepcopy(self._items) if enabled else None
        self._publish_snapshot(enabled, snapshot)

    def default_config(self) -> dict[str, Any]:
        return {"enabled": True, "max_items": DEFAULT_MAX_ITEMS, "ttl_hours": DEFAULT_TTL_HOURS}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        cfg["max_items"] = parse_int(raw, "max_items", cfg["max_items"], lo=MIN_MAX_ITEMS, hi=MAX_MAX_ITEMS)
        cfg["ttl_hours"] = parse_int(raw, "ttl_hours", cfg["ttl_hours"], lo=MIN_TTL_HOURS, hi=MAX_TTL_HOURS)
        return cfg

    def _store_path(self) -> Path | None:
        return (self.cache_root / STORAGE_FILENAME) if self.cache_root is not None else None

    def _recompute_state_locked(self) -> None:
        if not self._is_enabled_locked():
            self._state = "disabled"
        elif not self._in_cycle_locked():
            self._state = "idle"
        else:
            self._state = "ready" if self._items else "empty"

    def _load_from_disk(self) -> list[dict[str, Any]]:
        doc = read_json_file(self._store_path(), log=self.log, label="media_history")
        raw_items = doc.get("items") if isinstance(doc, Mapping) else doc
        if not isinstance(raw_items, list):
            return []
        items: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for entry in raw_items:
            cleaned = _sanitize_stored_item(entry)
            if cleaned is not None:
                _match_cover(items, cleaned)
                if cleaned["key"] not in seen_keys:
                    seen_keys.add(cleaned["key"])
                    items.append(cleaned)
                    if len(items) >= MAX_MAX_ITEMS:
                        break
        return items

    def _persist_current(self) -> None:
        path = self._store_path()
        if path is None:
            return
        with self._io_lock:
            with self._lock:
                snapshot = copy.deepcopy(self._items)
            if not snapshot:
                remove_file_quiet(path)
                return
            write_json_atomic(
                path, {"v": STORAGE_VERSION, "items": snapshot},
                prefix=".media_history.", log=self.log, label="media_history",
            )

    def _prune_locked(self, now: float) -> bool:
        ttl_hours = int(self._config.get("ttl_hours", DEFAULT_TTL_HOURS))
        max_items = int(self._config.get("max_items", DEFAULT_MAX_ITEMS))
        kept = [it for it in self._items if it["played_at"] > now - ttl_hours * 3600.0] if ttl_hours > 0 else list(self._items)
        kept = kept[:max_items]
        changed = len(kept) != len(self._items)
        if changed:
            self._items = kept
        return changed

    def _publish_snapshot(self, enabled: bool, snapshot: list[dict[str, Any]] | None) -> None:
        if not enabled:
            self.hub.clear_provider(self.topic_prefix, state="disabled")
        elif snapshot:
            self.hub.publish_provider(self.topic_prefix, {"items": snapshot}, state="ready")
        else:
            self.hub.clear_provider(self.topic_prefix, state="empty")

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        with self._lock:
            should_reload = not self._dirty
        disk_items = self._load_from_disk() if should_reload else None

        with self._lock:
            if disk_items is not None and not self._dirty:
                self._items = disk_items
            self._config = dict(validated)
            pruned = self._prune_locked(self._wall())
            enabled = self._is_enabled_locked()
            self._error = None
            if not enabled:
                self._active_keys = set()
            self._recompute_state_locked()
            snapshot = copy.deepcopy(self._items) if enabled else None
            persist_pruned = pruned and self._dirty

        if persist_pruned:
            self._persist_current()
        self._publish_snapshot(enabled, snapshot)

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        should_publish = False
        snapshot: list[dict[str, Any]] | None = None
        with self._lock:
            enabled, _, matched = self._sync_cycle_locked(cycle_keys)
            if not enabled:
                return
            if not matched:
                self._last_active_key = None
                return
            pruned = self._prune_locked(self._wall())
            self._recompute_state_locked()
            if pruned or self._items:
                should_publish, snapshot = True, copy.deepcopy(self._items)
        if should_publish:
            self._publish_snapshot(True, snapshot)

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        should_publish = False
        snapshot: list[dict[str, Any]] | None = None
        with self._lock:
            enabled, _, _ = self._sync_active_locked(active_keys)
            if not enabled or not self._in_cycle_locked():
                if enabled:
                    self._state = "idle"
                return
            pruned = self._prune_locked(self._wall())
            self._recompute_state_locked()
            if pruned:
                should_publish, snapshot = True, copy.deepcopy(self._items)
        if should_publish:
            self._publish_snapshot(True, snapshot)

    def on_media_track(self, track: Mapping[str, Any] | None) -> None:
        """Record a playing track or upgrade its artwork without ever clearing on player stop."""
        if track is None or not track.get("has_media"):
            with self._lock:
                self._last_active_key = None
            return
        with self._lock:
            if not self._is_enabled_locked() or not self._in_cycle_locked():
                return

        title = _clean_text(track.get("title"), MAX_TITLE_CHARS)
        artist = _clean_text(track.get("artist"), MAX_TEXT_CHARS)
        album = _clean_text(track.get("album"), MAX_TEXT_CHARS)
        app = _clean_text(track.get("app"), MAX_APP_CHARS)
        artwork_id = _clean_text(track.get("artwork_id"), MAX_ARTWORK_ID_CHARS)
        artwork_color = _clean_text(track.get("artwork_color"), MAX_COLOR_CHARS)
        artwork = _clean_artwork(track.get("artwork"))
        if not title and not artwork_id:
            return
        key = _track_key(app, title, artist, album)

        with self._lock:
            if not self._is_enabled_locked() or not self._in_cycle_locked():
                return
            now = round(float(self._wall()), 3)
            self._prune_locked(now)

            cover = {"artwork_id": artwork_id, "artwork": artwork, "artwork_color": artwork_color}
            _match_cover(self._items, cover)
            match_idx = next((i for i, it in enumerate(self._items) if it["key"] == key), None)
            if match_idx is None and artwork_id:
                match_idx = next(
                    (i for i, it in enumerate(self._items) if it["cover_id"] == cover["cover_id"]
                     and _same_track_for_artwork_merge(it, title, artist)),
                    None,
                )

            if match_idx is not None:
                ex = self._items[match_idx]
                if not artwork and ex["artwork"]:
                    cover = {k: ex[k] for k in _COVER_FIELDS}
                elif artwork and not artwork_color and cover["cover_id"] == ex["cover_id"]:
                    cover["artwork_color"] = cover["artwork_color"] or ex["artwork_color"]
                merged_title, merged_artist = title or ex["title"], artist or ex["artist"]
                merged_album, merged_app = album or ex["album"], app or ex["app"]
                entry = {
                    "key": _track_key(merged_app, merged_title, merged_artist, merged_album),
                    "title": merged_title,
                    "artist": merged_artist,
                    "album": merged_album,
                    "app": merged_app,
                    **cover,
                    "played_at": now,
                }
                if match_idx == 0 and self._last_active_key == entry["key"] and all(ex[f] == entry[f] for f in _CONTENT_FIELDS):
                    return
                self._items.pop(match_idx)
                self._items = [it for it in self._items if it["key"] != entry["key"]]
            else:
                entry = {
                    "key": key, "title": title, "artist": artist, "album": album, "app": app,
                    **cover, "played_at": now,
                }

            self._items.insert(0, entry)
            self._last_active_key = entry["key"]
            self._dirty = True
            self._prune_locked(now)
            self._recompute_state_locked()
            snapshot = copy.deepcopy(self._items)

        self._persist_current()
        self._publish_snapshot(True, snapshot)

    def refresh(self) -> None:
        with self._lock:
            if not self._is_enabled_locked():
                return
            pruned = self._prune_locked(self._wall())
            self._recompute_state_locked()
            snapshot = copy.deepcopy(self._items)
            store_path = self._store_path()
            persist_pruned = pruned and (self._dirty or (store_path is not None and store_path.is_file()))
        if persist_pruned:
            self._persist_current()
        self._publish_snapshot(True, snapshot)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._dirty = True
            self._last_active_key = self._error = None
            enabled = self._is_enabled_locked()
            self._state = "empty" if enabled else "disabled"
        self._persist_current()
        self.hub.clear_provider(self.topic_prefix, state="empty" if enabled else "disabled")

    def status(self) -> dict[str, Any]:
        should_publish = False
        snapshot: list[dict[str, Any]] | None = None
        with self._lock:
            pruned = self._prune_locked(self._wall())
            count = len(self._items)
            enabled, in_cycle = self._is_enabled_locked(), self._in_cycle_locked()
            self._recompute_state_locked()
            base = super().status()
            if pruned and enabled and in_cycle:
                should_publish, snapshot = True, copy.deepcopy(self._items)
        if should_publish:
            self._publish_snapshot(True, snapshot)
        base["count"] = count
        return base


def apply(ctx):
    return ctx.create(MediaHistoryProvider)
