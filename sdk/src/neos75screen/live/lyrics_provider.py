"""Synchronized lyrics feed provider: LRC parser, local .lrc files, and public online lookup.

Fetches lyrics asynchronously off the render loop using a monotonic generation counter so rapid
track changes immediately clear previous lyrics and discard any stale in-flight fetch results.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._provider_util import parse_bool, parse_str
from .capabilities import FeedProvider

MAX_CACHE_TRACKS = 64
MAX_LYRICS_LINES = 400
MAX_LINE_LEN = 240
MAX_LRC_BYTES = 512 * 1024
ONLINE_TIMEOUT_S = 5.0
TRANS_MATCH_WINDOW_S = 0.25
SAME_LINE_TOLERANCE_S = 0.05

_TIME_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_OFFSET_RE = re.compile(r"\[offset\s*:\s*([+-]?\d+)\s*\]", re.IGNORECASE)
_ENHANCED_TAG_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BRACKET_RE = re.compile(r"\s*[\(\（\[\【][^\)\）\]\】]{0,60}[\)\）\]\】]")
_COMPACT_RE = re.compile(r"[\W_]+")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:/|、|,|，|;|&|\b(?:feat\.?|ft\.?|featuring|with)\b|[×✕])\s*", re.IGNORECASE)
_NON_VOCAL_RE = re.compile(
    r"(纯音乐|伴奏|钢琴版|钢琴曲|轻音乐|器乐|卡拉ok|instrumental|karaoke|off\s*vocal|backing\s*track|piano\s*ver)",
    re.IGNORECASE,
)
_PURE_MUSIC_LINE_RE = re.compile(r"^纯音乐[，,\s]*请欣赏[。！!]*$")
_PLACEHOLDER_LYRIC_MIN_TS = 3540.0  # e.g. NetEase [99:00.00] placeholder lines


def _clean_line(text: str) -> str:
    return " ".join(text.split())[:MAX_LINE_LEN]


def _extract_raw_lrc(text: str) -> tuple[list[tuple[float, int, str]], int | None]:
    if not isinstance(text, str) or not text:
        return [], None
    offset_ms: int | None = None
    entries: list[tuple[float, int, str]] = []
    order = 0
    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = list(_TIME_TAG_RE.finditer(line))
        if not matches:
            if (off_m := _OFFSET_RE.search(line)) is not None:
                try:
                    offset_ms = int(off_m.group(1))
                except ValueError:
                    pass
            continue
        body = _clean_line(_ENHANCED_TAG_RE.sub("", _TIME_TAG_RE.sub("", line)))
        if not body:
            continue
        for m in matches:
            frac = m.group(3)
            ts = int(m.group(1)) * 60.0 + int(m.group(2)) + (int(frac) / (10 ** len(frac)) if frac else 0.0)
            entries.append((ts, order, body))
            order += 1
    return entries, offset_ms


def _apply_offset(entries: list[tuple[float, int, str]], offset_ms: int) -> list[tuple[float, int, str]]:
    shift_s = offset_ms / 1000.0
    adjusted = [(max(0.0, round(ts - shift_s, 3)), order, body) for ts, order, body in entries]
    adjusted.sort(key=lambda item: (item[0], item[1]))
    return adjusted


def parse_lrc(text: str, tlyric_text: str | None = None) -> list[dict[str, Any]]:
    """Parse LRC text (and optional translation LRC) into sorted `{t, text, trans}` lines."""
    raw_main, main_offset = _extract_raw_lrc(text)
    if not raw_main:
        return []
    eff_offset = main_offset or 0
    lines: list[dict[str, Any]] = []
    for ts, _order, body in _apply_offset(raw_main, eff_offset):
        if lines and abs(ts - lines[-1]["t"]) <= SAME_LINE_TOLERANCE_S:
            if not lines[-1]["trans"] and body != lines[-1]["text"]:
                lines[-1]["trans"] = body
            continue
        lines.append({"t": ts, "text": body, "trans": ""})
        if len(lines) >= MAX_LYRICS_LINES:
            break

    if tlyric_text and isinstance(tlyric_text, str):
        raw_trans, trans_offset = _extract_raw_lrc(tlyric_text)
        if raw_trans:
            trans_items = [(ts, body) for ts, _order, body in _apply_offset(raw_trans, eff_offset if trans_offset is None else trans_offset)]
            used = [False] * len(trans_items)
            for item in lines:
                if item["trans"]:
                    continue
                best_idx, best_diff, target_t = -1, TRANS_MATCH_WINDOW_S + 1e-6, item["t"]
                for idx, (t_ts, _) in enumerate(trans_items):
                    if used[idx]:
                        continue
                    diff = abs(t_ts - target_t)
                    if diff <= TRANS_MATCH_WINDOW_S and diff < best_diff:
                        best_diff, best_idx = diff, idx
                    elif t_ts - target_t > TRANS_MATCH_WINDOW_S:
                        break
                if best_idx >= 0:
                    used[best_idx] = True
                    if trans_items[best_idx][1] != item["text"]:
                        item["trans"] = trans_items[best_idx][1]
    return lines[:MAX_LYRICS_LINES]


def _normalize_track_key(artist: str, title: str) -> tuple[str, str]:
    return (" ".join(artist.split()).lower(), " ".join(title.split()).lower())


def _safe_filename_part(value: str) -> str:
    return " ".join(_UNSAFE_FILENAME_RE.sub(" ", value or "").replace("..", " ").split()).strip(" .")


def _decode_lrc_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def load_local_lrc(lyrics_dir: str, title: str, artist: str) -> list[dict[str, Any]] | None:
    """Search `lyrics_dir` for a matching `.lrc` file without allowing path traversal."""
    if not lyrics_dir or not title.strip():
        return None
    try:
        base = Path(lyrics_dir).expanduser().resolve()
    except OSError:
        return None
    safe_title, safe_artist = _safe_filename_part(title), _safe_filename_part(artist)
    if not base.is_dir() or not safe_title:
        return None

    candidates = list(dict.fromkeys(
        ([f"{safe_artist} - {safe_title}.lrc", f"{safe_title} - {safe_artist}.lrc"] if safe_artist else [])
        + [f"{safe_title}.lrc"]
    ))

    resolved_path: Path | None = None
    for name in candidates:
        try:
            real = (base / name).resolve()
            if real.parent == base and real.is_file():
                resolved_path = real
                break
        except OSError:
            continue

    if resolved_path is None:
        wanted_lower = {name.lower() for name in candidates}
        try:
            with os.scandir(base) as entries:
                by_lower = {
                    e.name.lower(): Path(e.path)
                    for e in entries
                    if e.name.lower() in wanted_lower and e.is_file(follow_symlinks=False)
                }
            resolved_path = next((by_lower[n.lower()] for n in candidates if n.lower() in by_lower), None)
        except OSError:
            return None

    if resolved_path is None:
        return None
    try:
        info = resolved_path.stat()
        if not (0 < info.st_size <= MAX_LRC_BYTES):
            return None
        return parse_lrc(_decode_lrc_bytes(resolved_path.read_bytes())) or None
    except OSError:
        return None


def _http_get_json(url: str, timeout: float = ONLINE_TIMEOUT_S) -> dict[str, Any] | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; Neos75Screen/1.0)",
            "Referer": "https://music.163.com/",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed HTTPS host
        if getattr(resp, "status", 200) != 200:
            return None
        raw = resp.read(MAX_LRC_BYTES + 1)
        if not raw or len(raw) > MAX_LRC_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8", errors="replace"))
        return doc if isinstance(doc, dict) else None


def _compact_match(text: str) -> str:
    return _COMPACT_RE.sub("", text.lower())


def _base_match(text: str) -> str:
    stripped = _BRACKET_RE.sub(" ", text).strip()
    return _compact_match(stripped) if stripped else _compact_match(text)


def _split_artist_tokens(artist: str) -> list[str]:
    if not artist or not artist.strip():
        return []
    tokens = [_compact_match(part) for part in _ARTIST_SPLIT_RE.split(artist)]
    full = _compact_match(artist)
    seen = [t for t in dict.fromkeys(tokens) if t]
    if full and full not in seen:
        seen.append(full)
    return seen


def _collect_netease_artists(song: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for artist in (song.get("artists") or song.get("ar") or []):
        if not isinstance(artist, Mapping):
            continue
        for raw in (artist.get("name"), *(artist.get("alias") or [])):
            if isinstance(raw, str) and (compact := _compact_match(raw)):
                names.append(compact)
    return list(dict.fromkeys(names))


def _title_match_score(want_full: str, want_base: str, raw_name: str, *, is_alias: bool = False) -> int:
    cand_full = _compact_match(raw_name)
    cand_base = _base_match(raw_name)
    if not cand_full:
        return 0
    if cand_full == want_full:
        return 3 if is_alias else 4
    if want_base and cand_base and cand_base == want_base:
        return 3
    if want_base and cand_base:
        shorter, longer = (want_base, cand_base) if len(want_base) <= len(cand_base) else (cand_base, want_base)
        if len(shorter) >= 4 and (len(shorter) / len(longer)) >= 0.75 and shorter in longer:
            return 2
    return 0


def _pick_netease_song_id(songs: list[Any], title: str, artist: str) -> int | None:
    want_full, want_base = _compact_match(title), _base_match(title)
    if not want_full:
        return None
    want_artists = _split_artist_tokens(artist)
    want_non_vocal = bool(_NON_VOCAL_RE.search(title))
    best_id, best_score = None, 0
    for song in songs:
        if not isinstance(song, dict) or not isinstance(sid := song.get("id"), int) or sid <= 0:
            continue
        raw_name = str(song.get("name") or "")
        title_score = _title_match_score(want_full, want_base, raw_name)
        for alias in (song.get("alias") or []):
            if isinstance(alias, str):
                title_score = max(title_score, _title_match_score(want_full, want_base, alias, is_alias=True))
        if title_score == 0:
            continue

        non_vocal_mismatch = bool(_NON_VOCAL_RE.search(raw_name)) and not want_non_vocal
        if want_artists:
            cand_artists = _collect_netease_artists(song)
            if any(wa == ca for wa in want_artists for ca in cand_artists):
                artist_score = 4
            elif any(
                len(shorter) >= 2 and shorter in longer
                for wa in want_artists
                for ca in cand_artists
                for shorter, longer in ((wa, ca) if len(wa) <= len(ca) else (ca, wa),)
            ):
                artist_score = 2
            else:
                continue  # Known artist must match; avoid cross-artist false matches.
        else:
            if title_score < 4 or non_vocal_mismatch:
                continue  # Without artist metadata, require an exact vocal title match.
            artist_score = 0

        score = title_score + artist_score - (2 if non_vocal_mismatch else 0)
        if score >= 4 and score > best_score:
            best_score, best_id = score, sid
    return best_id


def _is_placeholder_netease_lrc(lrc_text: str) -> bool:
    parsed = parse_lrc(lrc_text)
    if not parsed:
        return True
    if len(parsed) == 1:
        line = parsed[0]
        if line["t"] >= _PLACEHOLDER_LYRIC_MIN_TS or _PURE_MUSIC_LINE_RE.match(line["text"]):
            return True
    return False


def fetch_netease_lyrics(title: str, artist: str, *, timeout: float = ONLINE_TIMEOUT_S) -> tuple[str, str | None] | None:
    """Fetch public `(lrc_text, tlyric_text)` from NetEase Cloud Music without credentials."""
    query = f"{title} {artist}".strip() if artist.strip() else title.strip()
    if not query:
        return None
    search_doc = _http_get_json(f"https://music.163.com/api/search/get?s={urllib.parse.quote(query, safe='')}&type=1&limit=5&offset=0", timeout=timeout)
    songs = (search_doc.get("result") or {}).get("songs") if isinstance(search_doc, dict) and isinstance(search_doc.get("result"), dict) else None
    song_id = _pick_netease_song_id(songs, title, artist) if isinstance(songs, list) and songs else None
    if song_id is None:
        return None
    lyric_doc = _http_get_json(f"https://music.163.com/api/song/lyric?id={song_id}&lv=1&tv=1", timeout=timeout)
    if not lyric_doc or lyric_doc.get("nolyric") or lyric_doc.get("uncollected"):
        return None
    lrc_text = lyric_doc.get("lrc", {}).get("lyric") if isinstance(lyric_doc.get("lrc"), dict) else ""
    if not isinstance(lrc_text, str) or not lrc_text.strip() or _is_placeholder_netease_lrc(lrc_text):
        return None
    tlyric = lyric_doc.get("tlyric", {}).get("lyric") if isinstance(lyric_doc.get("tlyric"), dict) else None
    return lrc_text, (tlyric if isinstance(tlyric, str) and tlyric.strip() else None)


OnlineFetcher = Callable[[str, str], tuple[str, str | None] | list[dict[str, Any]] | None]


class LyricsProvider(FeedProvider):
    """Publishes `lyrics` (`{title, artist, lines}`) for the currently playing track."""

    name = "lyrics"
    title = "同步歌词"
    description = "按当前曲目异步读取本地 .lrc 歌词或公开歌词源，支持双语译文。"
    topic_prefix = "lyrics"
    exact_topic = True
    opt_in = False
    privacy_sensitive = False

    def __init__(
        self,
        hub: Any,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        online_fetcher: OnlineFetcher | None = None,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log)
        self._online_fetcher: OnlineFetcher = online_fetcher or fetch_netease_lyrics
        self._closed = False
        self._generation = 0
        self._current_track: dict[str, Any] | None = None
        self._cache: OrderedDict[tuple[str, str], list[dict[str, Any]]] = OrderedDict()
        self._threads: set[threading.Thread] = set()

    def default_config(self) -> dict[str, Any]:
        return {"enabled": True, "lyrics_dir": "", "online": True}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        if "lyrics_dir" in raw:
            val = parse_str(raw, "lyrics_dir", cfg["lyrics_dir"], strip=False)
            if _CONTROL_RE.search(val):
                raise ValueError("lyrics_dir 不能包含控制字符")
            cleaned = val.strip()
            if len(cleaned) > 512:
                raise ValueError("lyrics_dir 路径过长")
            cfg["lyrics_dir"] = cleaned
        cfg["online"] = parse_bool(raw, "online", cfg["online"])
        return cfg

    def _has_playable_track_locked(self) -> bool:
        t = self._current_track
        return bool(t and t.get("has_media") and str(t.get("title") or "").strip())

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        should_resolve = was_disabled = False
        with self._lock:
            source_changed = (
                validated["lyrics_dir"] != self._config.get("lyrics_dir")
                or validated["online"] != self._config.get("online")
            )
            self._config = validated
            if source_changed:
                self._cache.clear()
            if not validated["enabled"]:
                self._generation += 1
                self._error, self._state, was_disabled = None, "disabled", True
            elif self._active_keys and not self._closed and self._has_playable_track_locked():
                should_resolve = True
            else:
                self._state = "idle"
        if was_disabled:
            self.hub.clear_provider(self.topic_prefix, state="disabled")
        elif should_resolve:
            self._resolve_current_track(force=source_changed)

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        clear_empty = False
        with self._lock:
            enabled, _, matched = self._sync_cycle_locked(cycle_keys)
            if enabled and not matched:
                self._generation += 1
                self._current_track, self._error, self._state, clear_empty = None, None, "idle", True
        if clear_empty:
            self.hub.clear_provider(self.topic_prefix, state="empty")

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        trigger = False
        with self._lock:
            enabled, prev_active, matched = self._sync_active_locked(active_keys, keep_when_disabled=True)
            if not enabled:
                return
            if not matched:
                self._generation += 1
                return
            trigger = (not prev_active) and self._has_playable_track_locked()
        if trigger:
            self._resolve_current_track(force=False)

    def on_media_track(self, track: Mapping[str, Any] | None) -> None:
        """React to active playback track changes without blocking the caller."""
        has_media = bool(track and track.get("has_media"))
        title = str(track.get("title") or "") if track else ""
        artist = str(track.get("artist") or "") if track else ""
        identity = (has_media, title, artist)

        with self._lock:
            prev = self._current_track
            if prev is not None and identity == (bool(prev.get("has_media")), str(prev.get("title") or ""), str(prev.get("artist") or "")):
                return
            self._current_track = {"has_media": has_media, "title": title, "artist": artist}
            self._generation += 1
            if not self._is_enabled_locked() or self._closed:
                return
            clear_only = not has_media or not title.strip()
            is_active = bool(self._active_keys)
            if clear_only:
                self._error, self._state = None, ("empty" if is_active else "idle")

        self.hub.clear_provider(self.topic_prefix, state="empty")
        if not clear_only and is_active:
            self._resolve_current_track(force=False, already_cleared=True)

    def refresh(self) -> None:
        with self._lock:
            if not self._is_enabled_locked() or self._closed:
                return
            if self._has_playable_track_locked():
                t = self._current_track
                assert t is not None
                self._cache.pop(_normalize_track_key(str(t.get("artist") or ""), str(t.get("title") or "")), None)
            else:
                self._cache.clear()
                self.hub.clear_provider(self.topic_prefix, state="empty")
                return
        self._resolve_current_track(force=True, ignore_subscription=True)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._generation += 1
            self._active_keys.clear()
            threads = list(self._threads)
        for t in threads:
            if t is not threading.current_thread() and t.is_alive():
                t.join(timeout=0.5)

    # --- async resolution ----------------------------------------------------

    def _publish_result(self, payload: dict[str, Any] | None, *, already_cleared: bool = False) -> None:
        if payload is not None:
            self.hub.publish_provider(self.topic_prefix, payload, state="ready")
        elif not already_cleared:
            self.hub.clear_provider(self.topic_prefix, state="empty")

    def _resolve_current_track(
        self,
        *,
        force: bool,
        already_cleared: bool = False,
        ignore_subscription: bool = False,
    ) -> None:
        with self._lock:
            if self._closed or not self._is_enabled_locked() or (not ignore_subscription and not self._active_keys):
                return
            if not self._has_playable_track_locked():
                self._state = "empty"
                self.hub.clear_provider(self.topic_prefix, state="empty")
                return
            assert self._current_track is not None
            title, artist = str(self._current_track["title"]), str(self._current_track.get("artist") or "")
            key = _normalize_track_key(artist, title)
            if not force and key in self._cache:
                lines = self._cache[key]
                self._cache.move_to_end(key)
                self._error = None
                self._state = "ready" if lines else "empty"
                payload = {"title": title, "artist": artist, "lines": [dict(r) for r in lines]} if lines else None
                cached_hit = True
            else:
                self._generation += 1
                gen = self._generation
                lyrics_dir, online = str(self._config.get("lyrics_dir") or ""), bool(self._config.get("online", True))
                self._state, payload, cached_hit = "loading", None, False

        if cached_hit:
            self._publish_result(payload, already_cleared=already_cleared)
            return
        if not already_cleared:
            self.hub.clear_provider(self.topic_prefix, state="empty")

        worker = threading.Thread(
            target=self._fetch_worker,
            args=(gen, title, artist, lyrics_dir, online, ignore_subscription),
            name=f"neos75-lyrics-{gen}",
            daemon=True,
        )
        with self._lock:
            self._threads.add(worker)
        worker.start()

    def _put_cache_locked(self, key: tuple[str, str], lines: list[dict[str, Any]]) -> None:
        self._cache[key] = [dict(row) for row in lines]
        self._cache.move_to_end(key)
        while len(self._cache) > MAX_CACHE_TRACKS:
            self._cache.popitem(last=False)

    def _fetch_worker(
        self,
        gen: int,
        title: str,
        artist: str,
        lyrics_dir: str,
        online: bool,
        ignore_subscription: bool,
    ) -> None:
        lines: list[dict[str, Any]] | None = None
        err_msg: str | None = None
        cacheable = True
        try:
            if lyrics_dir:
                lines = load_local_lrc(lyrics_dir, title, artist)
            if lines is None and online:
                try:
                    fetched = self._online_fetcher(title, artist)
                    if isinstance(fetched, list):
                        lines = [
                            {
                                "t": round(float(item["t"]), 3),
                                "text": _clean_line(str(item.get("text") or "")),
                                "trans": _clean_line(str(item.get("trans") or "")),
                            }
                            for item in fetched
                            if isinstance(item, Mapping) and str(item.get("text") or "").strip()
                        ][:MAX_LYRICS_LINES]
                    elif isinstance(fetched, tuple) and fetched:
                        lines = parse_lrc(fetched[0] or "", fetched[1] if len(fetched) > 1 else None)
                    elif isinstance(fetched, str):
                        lines = parse_lrc(fetched)
                except Exception as exc:  # noqa: BLE001
                    cacheable, err_msg = False, str(exc)
                    self.log(f"lyrics online lookup failed: {exc}")

            key = _normalize_track_key(artist, title)
            with self._lock:
                if gen != self._generation or self._closed or not self._is_enabled_locked() or (not ignore_subscription and not self._active_keys):
                    return
                final_lines = lines or []
                if cacheable:
                    self._put_cache_locked(key, final_lines)
                self._error = err_msg
                self._state = "ready" if final_lines else "empty"
                payload = {"title": title, "artist": artist, "lines": [dict(r) for r in final_lines]} if final_lines else None
            self._publish_result(payload)
        finally:
            with self._lock:
                self._threads.discard(threading.current_thread())
