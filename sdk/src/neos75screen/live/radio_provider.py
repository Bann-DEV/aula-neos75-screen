"""Background internet radio provider (`radio`).

Manages curated domestic and international radio stations, user-added or M3U-imported
stations, Radio Browser search, stream health probing, and persistent playback state.
Actual audio decoding runs in the desktop app's persistent background audio host so
users can choose whether to continue playback when switching pages.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ._provider_util import (
    clamp_int as _clamp_int,
    parse_bool,
    read_json_file,
    write_json_atomic,
)
from .capabilities import DesktopProvider
from .feeds import FeedHub
from .radio_network import is_safe_stream_url, open_public

STORAGE_VERSION = 2
STORAGE_FILENAME = "radio_state.json"
MAX_STATIONS = 120
MAX_M3U_BYTES = 256 * 1024
RADIO_BROWSER_HOSTS = (
    "de1.api.radio-browser.info",
    "nl1.api.radio-browser.info",
    "at1.api.radio-browser.info",
)

VALID_PLAYER_STATES = frozenset({"idle", "buffering", "playing", "error"})

BUILTIN_STATIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "cnr1",
        "name": "中央广播电视总台 · 中国之声",
        "short_name": "中国之声",
        "freq": "106.1",
        "group": "国内",
        "url": "https://ngcdn001.cnr.cn/live/zgzs/index.m3u8",
        "fallback_urls": ["https://ngcdn002.cnr.cn/live/zgzs/index.m3u8"],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "cnr2",
        "name": "中央广播电视总台 · 经济之声",
        "short_name": "经济之声",
        "freq": "96.6",
        "group": "国内",
        "url": "https://ngcdn002.cnr.cn/live/jjzs/index.m3u8",
        "fallback_urls": ["https://ngcdn001.cnr.cn/live/jjzs/index.m3u8"],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "cnr3",
        "name": "中央广播电视总台 · 音乐之声",
        "short_name": "音乐之声",
        "freq": "90.0",
        "group": "音乐",
        "url": "https://ngcdn001.cnr.cn/live/yyzs/index.m3u8",
        "fallback_urls": ["https://ngcdn002.cnr.cn/live/yyzs/index.m3u8"],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "bj974",
        "name": "北京音乐广播 FM 97.4",
        "short_name": "北京音乐",
        "freq": "97.4",
        "group": "音乐",
        "url": "https://ls.qingting.fm/live/332.m3u8",
        "fallback_urls": [],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "sh1017",
        "name": "上海动感 101",
        "short_name": "动感 101",
        "freq": "101.7",
        "group": "音乐",
        "url": "https://ls.qingting.fm/live/274.m3u8",
        "fallback_urls": [],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "sh947",
        "name": "上海经典 947",
        "short_name": "经典 947",
        "freq": "94.7",
        "group": "古典",
        "url": "https://ls.qingting.fm/live/267.m3u8",
        "fallback_urls": [],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "gd993",
        "name": "广东音乐之声 FM 99.3",
        "short_name": "广东音乐",
        "freq": "99.3",
        "group": "音乐",
        "url": "https://ls.qingting.fm/live/1260.m3u8",
        "fallback_urls": [],
        "format": "hls",
        "bitrate": 64,
        "builtin": True,
    },
    {
        "id": "rthk2",
        "name": "香港电台第二台 RTHK 2",
        "short_name": "RTHK 2",
        "freq": "94.8",
        "group": "港台",
        "url": "https://stm.rthk.hk/radio2",
        "fallback_urls": ["https://rthkradio2-live.akamaized.net/hls/live/2040078/radio2/index_64_a.m3u8"],
        "format": "mp3",
        "bitrate": 128,
        "builtin": True,
    },
    {
        "id": "somafm_groove",
        "name": "SomaFM · Groove Salad",
        "short_name": "Groove Salad",
        "freq": "",
        "group": "国际",
        "url": "https://ice1.somafm.com/groovesalad-128-mp3",
        "fallback_urls": ["https://ice2.somafm.com/groovesalad-128-mp3"],
        "format": "mp3",
        "bitrate": 128,
        "builtin": True,
    },
    {
        "id": "somafm_drone",
        "name": "SomaFM · Drone Zone",
        "short_name": "Drone Zone",
        "freq": "",
        "group": "国际",
        "url": "https://ice1.somafm.com/dronezone-128-mp3",
        "fallback_urls": ["https://ice2.somafm.com/dronezone-128-mp3"],
        "format": "mp3",
        "bitrate": 128,
        "builtin": True,
    },
    {
        "id": "nightride",
        "name": "Nightride FM · Synthwave",
        "short_name": "Nightride FM",
        "freq": "",
        "group": "国际",
        "url": "https://stream.nightride.fm/nightride.mp3",
        "fallback_urls": [],
        "format": "mp3",
        "bitrate": 192,
        "builtin": True,
    },
    {
        "id": "jazz24",
        "name": "Jazz24 · Seattle",
        "short_name": "Jazz24",
        "freq": "88.5",
        "group": "国际",
        "url": "https://knkx-live-a.edge.audiocdn.com/6285_128k",
        "fallback_urls": [],
        "format": "mp3",
        "bitrate": 128,
        "builtin": True,
    },
)

_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_FREQ_RE = re.compile(r"(\d{2,3}(?:\.\d)?)")

# v1 saved the entire catalog. Upgrade only unedited built-in sources, keeping
# user names, groups, order, deletions, and any custom URL or backup intact.
_V1_SOURCES = {
    **{key: (f"https://lhttp.qingting.fm/live/{number}/64k.mp3", [])
       for key, number in (("bj974", 332), ("sh1017", 274), ("sh947", 267), ("gd993", 1260))},
    **{f"cnr{i}": (f"https://lhttp.qingting.fm/live/{385+i}/64k.mp3",
                   [f"http://ngcdn00{i}.cnr.cn/live/{path}/index.m3u8"])
       for i, path in enumerate(("zgzs", "jjzs", "yyzs"), 1)},
    "rthk2": ("https://rthkaudio2-lh.akamaihd.net/i/radio2_1@355865/master.m3u8", ["https://stm.rthk.hk/radio2"]),
    "jazz24": ("https://live.wostreaming.net/direct/ppm-jazz24mp3-ibc1", []),
}


def _infer_format(url: str, declared: str = "") -> str:
    d = (declared or "").strip().lower()
    if d in ("mp3", "aac", "hls", "ogg", "flac"):
        return d
    low = url.lower()
    if ".m3u8" in low:
        return "hls"
    if ".aac" in low:
        return "aac"
    if ".ogg" in low or ".opus" in low:
        return "ogg"
    return "mp3"


def _infer_freq(name: str) -> str:
    m = _FREQ_RE.search(name)
    if m:
        val = float(m.group(1))
        if 76.0 <= val <= 108.0:
            return f"{val:.1f}"
    return ""


def normalize_station(raw: Mapping[str, Any], index: int = 0) -> dict[str, Any] | None:
    """Validate and normalize a station dict. Returns None if URL is invalid."""
    url = str(raw.get("url") or "").strip()
    if not is_safe_stream_url(url):
        return None
    name = str(raw.get("name") or "").strip()[:80]
    if not name:
        name = urllib.parse.urlsplit(url).hostname or f"电台 {index + 1}"
    short_name = str(raw.get("short_name") or "").strip()[:28] or name[:18]
    raw_id = str(raw.get("id") or "").strip()
    sid = _ID_RE.sub("_", raw_id).strip("_")[:48]
    if not sid:
        sid = f"st_{hashlib.sha256(url.encode()).hexdigest()[:16]}"
    freq_raw = str(raw.get("freq") or "").strip()
    freq = freq_raw[:8] if freq_raw else _infer_freq(name)
    group = str(raw.get("group") or "自定义").strip()[:20] or "自定义"
    fallbacks_raw = raw.get("fallback_urls")
    fallbacks: list[str] = []
    if isinstance(fallbacks_raw, Sequence) and not isinstance(fallbacks_raw, (str, bytes)):
        for fb in fallbacks_raw[:4]:
            if is_safe_stream_url(fb) and str(fb).strip() != url:
                fallbacks.append(str(fb).strip())
    bitrate = _clamp_int(raw.get("bitrate"), 128, 16, 1411)
    fmt = _infer_format(url, str(raw.get("format") or ""))
    return {
        "id": sid,
        "name": name,
        "short_name": short_name,
        "freq": freq,
        "group": group,
        "url": url,
        "fallback_urls": fallbacks,
        "format": fmt,
        "bitrate": bitrate,
        "builtin": bool(raw.get("builtin", False)),
    }


def parse_m3u(text: str, *, default_group: str = "自定义") -> list[dict[str, Any]]:
    """Parse an M3U / M3U8 playlist into normalized station dicts."""
    if not isinstance(text, str):
        return []
    lines = text[:MAX_M3U_BYTES].splitlines()
    stations: list[dict[str, Any]] = []
    pending_name = ""
    pending_group = default_group
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            # Extract optional group-title="..." and trailing display name after comma
            gm = re.search(r'group-title="([^"]+)"', line, re.I)
            pending_group = (gm.group(1).strip()[:20] if gm else "") or default_group
            comma = line.rfind(",")
            pending_name = line[comma + 1 :].strip() if comma >= 0 else ""
            continue
        if line.startswith("#"):
            continue
        st = normalize_station(
            {"name": pending_name, "url": line, "group": pending_group, "builtin": False},
            index=len(stations),
        )
        pending_name = ""
        pending_group = default_group
        if st is not None:
            stations.append(st)
            if len(stations) >= MAX_STATIONS:
                break
    return stations


def probe_stream_url(url: str, *, timeout: float = 4.0) -> dict[str, Any]:
    """Check whether a radio stream URL is reachable and return basic ICY metadata."""
    if not is_safe_stream_url(url):
        return {"ok": False, "error": "不支持的电台地址"}
    t0 = time.perf_counter()
    try:
        with open_public(url, timeout=max(1.0, min(10.0, timeout)), probe=True) as (resp, _):
            status = int(getattr(resp, "status", 200) or 200)
            headers = resp.headers
            ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip()
            icy_name = (headers.get("icy-name") or "").strip()[:80]
            icy_br = _clamp_int(headers.get("icy-br"), 0, 0, 1411)
            # Read a tiny chunk to confirm bytes actually flow
            sample = resp.read(256)
            latency_ms = int(round((time.perf_counter() - t0) * 1000))
            return {
                "ok": 200 <= status < 400 and len(sample) > 0,
                "status": status,
                "content_type": ctype,
                "icy_name": icy_name,
                "icy_br": icy_br,
                "latency_ms": latency_ms,
                "error": None if len(sample) > 0 else "音频流无数据",
            }
    except (OSError, ValueError) as exc:
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "ok": False,
            "status": 0,
            "content_type": "",
            "icy_name": "",
            "icy_br": 0,
            "latency_ms": latency_ms,
            "error": str(exc)[:160],
        }


def search_radio_browser(
    query: str = "",
    *,
    country: str = "",
    tag: str = "",
    limit: int = 20,
    timeout: float = 5.0,
) -> list[dict[str, Any]]:
    """Query the public Radio Browser directory for playable stations."""
    params: dict[str, str] = {
        "limit": str(max(1, min(40, int(limit)))),
        "hidebroken": "true",
        "order": "clickcount",
        "reverse": "true",
    }
    if query.strip():
        params["name"] = query.strip()[:80]
    if country.strip():
        params["countrycode"] = country.strip().upper()[:4]
    if tag.strip():
        params["tag"] = tag.strip()[:40]
    qs = urllib.parse.urlencode(params)
    last_err: Exception | None = None
    for host in RADIO_BROWSER_HOSTS:
        url = f"https://{host}/json/stations/search?{qs}"
        try:
            with open_public(url, timeout=timeout) as (resp, _):
                raw = json.loads(resp.read(512 * 1024).decode("utf-8", errors="replace"))
            if not isinstance(raw, list):
                continue
            results: list[dict[str, Any]] = []
            seen_urls: set[str] = set()
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                stream_url = str(item.get("url_resolved") or item.get("url") or "").strip()
                if not stream_url or stream_url in seen_urls or not is_safe_stream_url(stream_url):
                    continue
                seen_urls.add(stream_url)
                st = normalize_station(
                    {
                        "id": f"rb_{str(item.get('stationuuid') or '')[:12]}",
                        "name": str(item.get("name") or "").strip(),
                        "group": str(item.get("countrycode") or "搜索").strip() or "搜索",
                        "url": stream_url,
                        "bitrate": item.get("bitrate") or 128,
                        "format": str(item.get("codec") or "").lower(),
                        "builtin": False,
                    },
                    index=len(results),
                )
                if st is not None:
                    st["country"] = str(item.get("countrycode") or "")[:4]
                    st["tags"] = str(item.get("tags") or "")[:80]
                    results.append(st)
            return results
        except (OSError, ValueError) as exc:
            last_err = exc
            continue
    raise RuntimeError(f"电台搜索不可用：{last_err or '网络不可达'}")


class RadioProvider(DesktopProvider):
    """Persistent background internet radio state & station catalog provider (`radio`)."""

    name = "radio"
    search_radio_browser = staticmethod(search_radio_browser)
    probe_stream_url = staticmethod(probe_stream_url)
    title = "网络收音机"
    description = "后台持续播放国内与国际网络电台，切页不断流，支持旋钮调台与自定义 M3U。"
    topic_prefix = "radio"
    exact_topic = True
    opt_in = False
    privacy_sensitive = False

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        on_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log)
        self._io_lock = threading.Lock()
        self._on_change = on_change
        self._stations: list[dict[str, Any]] = [copy.deepcopy(s) for s in BUILTIN_STATIONS]
        self._station_id: str = self._stations[0]["id"]
        self._group_filter: str = "全部"
        self._playback_key = None
        self._preferred: dict[str, int] = {}
        self._session = ""
        self._foreground = False
        self._playing: bool = False
        self._muted: bool = False
        self._volume: int = 75
        self._player_status: str = "idle"
        self._program: str = ""
        self._player_error: str | None = None
        self._signal: int = 4
        self._command_seq: int = 0
        self._tune_seq: int = 0

        loaded = self._load_from_disk()
        with self._lock:
            if loaded is not None:
                self._apply_loaded_locked(loaded)
            self._state = "ready" if self._is_enabled_locked() else "disabled"
            payload = self._payload_locked()
        self._publish(payload, notify_bus=False)

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "keep_playing": True,
            "white_noise": True,
        }

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        cfg["keep_playing"] = parse_bool(raw, "keep_playing", cfg["keep_playing"])
        cfg["white_noise"] = parse_bool(raw, "white_noise", cfg["white_noise"])
        return cfg

    def configure(self, config: Mapping[str, Any]) -> None:
        super().configure(config)
        with self._lock:
            if not self._is_enabled_locked():
                self._playing = False
                self._player_status = "idle"
                self._command_seq += 1
            payload = self._payload_locked()
        self._publish(payload, notify_bus=True)

    def _cycle_changed_locked(self, online: bool) -> None:
        if not online:
            self._foreground = self._playing = False
            self._player_status, self._player_error, self._program = "idle", None, ""
            self._command_seq += 1
        # Recompute the session under the same lock as play/select and stream validation.
        self._publish(self._payload_locked())

    def _store_path(self) -> Path | None:
        return (self.cache_root / STORAGE_FILENAME) if self.cache_root is not None else None

    def _load_from_disk(self) -> dict[str, Any] | None:
        doc = read_json_file(self._store_path(), log=self.log, label="radio")
        return dict(doc) if isinstance(doc, Mapping) else None

    def _apply_loaded_locked(self, doc: Mapping[str, Any]) -> None:
        raw_stations = doc.get("stations")
        preferred = doc.get("preferred_sources")
        defaults = {s["id"]: s for s in BUILTIN_STATIONS}
        if isinstance(raw_stations, list) and raw_stations:
            parsed: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for idx, item in enumerate(raw_stations[:MAX_STATIONS]):
                if not isinstance(item, Mapping):
                    continue
                st = normalize_station(item, index=idx)
                if st is not None and st["id"] not in seen_ids:
                    key = st["id"]
                    if (doc.get("v", 1) == 1 and st["builtin"]
                            and _V1_SOURCES.get(key) == (st["url"], st["fallback_urls"])):
                        for field in ("url", "fallback_urls", "format", "bitrate"):
                            st[field] = copy.deepcopy(defaults[key][field])
                    elif isinstance(preferred, dict):
                        slot = preferred.get(key)
                        if type(slot) is int and 0 < slot <= len(st["fallback_urls"]):
                            self._preferred[key] = slot
                    seen_ids.add(st["id"])
                    parsed.append(st)
            if parsed:
                self._stations = parsed
        sid = doc.get("station_id")
        if isinstance(sid, str) and any(s["id"] == sid for s in self._stations):
            self._station_id = sid
        else:
            self._station_id = self._stations[0]["id"]
        self._volume = _clamp_int(doc.get("volume"), 75, 0, 100)
        self._muted = bool(doc.get("muted", False))
        gf = doc.get("group_filter")
        if isinstance(gf, str) and gf.strip():
            self._group_filter = gf.strip()[:20]

    def _persist(self) -> None:
        path = self._store_path()
        if path is None:
            return
        with self._io_lock:
            with self._lock:
                doc = {
                    "v": STORAGE_VERSION,
                    "station_id": self._station_id,
                    "group_filter": self._group_filter,
                    "volume": self._volume,
                    "muted": self._muted,
                    "stations": copy.deepcopy(self._stations),
                    "preferred_sources": dict(self._preferred),
                }
            write_json_atomic(path, doc, prefix=".radio_state.", log=self.log, label="radio")

    def _groups_locked(self) -> list[str]:
        groups: list[str] = ["全部"]
        for st in self._stations:
            g = st.get("group") or "自定义"
            if g not in groups:
                groups.append(g)
        return groups

    def _filtered_stations_locked(self) -> list[dict[str, Any]]:
        if self._group_filter == "全部":
            return self._stations
        filtered = [s for s in self._stations if s.get("group") == self._group_filter]
        return filtered if filtered else self._stations

    def _current_station_locked(self) -> tuple[int, dict[str, Any]]:
        for idx, st in enumerate(self._stations):
            if st["id"] == self._station_id:
                return idx, st
        self._station_id = self._stations[0]["id"]
        return 0, self._stations[0]

    def playback(self):
        with self._lock:
            station = copy.deepcopy(self._current_station_locked()[1])
            station["preferred"] = self._preferred.get(station["id"], 0)
            return self._session, station

    def is_playing(self, session):
        with self._lock:
            return bool(session and self._session == session and self._playing)

    def _payload_locked(self) -> dict[str, Any]:
        idx, st = self._current_station_locked()
        key = (st["id"], st["url"], tuple(st["fallback_urls"]), self._tune_seq) if self._playing else None
        if self._playback_key != key:
            self._playback_key = key
            self._session = secrets.token_hex(12) if key else ""
            if key:
                self._player_status, self._player_error = "buffering", None
        groups = self._groups_locked()
        if self._group_filter not in groups:
            self._group_filter = "全部"
        return {
            "enabled": self._is_enabled_locked(),
            "in_cycle": self._in_cycle_locked(),
            "playing": self._playing,
            "session": self._session,
            "muted": self._muted,
            "volume": self._volume,
            "status": self._player_status if self._playing else "idle",
            "error": self._player_error,
            "signal": self._signal if self._playing else 0,
            "program": self._program,
            "station_index": idx,
            "station_count": len(self._stations),
            "station": {k: v for k, v in st.items() if k not in ("url", "fallback_urls")},
            "group_filter": self._group_filter,
            "groups": groups,
            "keep_playing": bool(self._config.get("keep_playing", True)),
            "white_noise": bool(self._config.get("white_noise", True)),
            "command_seq": self._command_seq,
            "tune_seq": self._tune_seq,
            "stations": [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "short_name": s["short_name"],
                    "freq": s["freq"],
                    "group": s["group"],
                    "format": s["format"],
                    "bitrate": s["bitrate"],
                    "builtin": s["builtin"],
                }
                for s in self._stations
            ],
        }

    def _publish(self, payload: dict[str, Any], *, notify_bus: bool = True) -> None:
        with self._lock:
            # Persistence may have yielded to a stop, removal or a newer tune.
            if payload["command_seq"] != self._command_seq:
                return
            if not self.enabled or not self.in_cycle:
                self.hub.clear_provider(self.topic_prefix, state="empty" if self.enabled else "disabled")
            else:
                self.hub.publish_provider(self.topic_prefix, payload, state="ready")
        if notify_bus and self._on_change is not None:
            try:
                self._on_change(payload)
            except Exception as exc:  # noqa: BLE001
                self.log(f"radio change hook: {exc}")

    def snapshot(self) -> dict[str, Any]:
        """Full radio state including station URLs (for HTTP API & audio host)."""
        with self._lock:
            snap = self._payload_locked()
            snap["stations_full"] = copy.deepcopy(self._stations)
            return snap

    def get_station_by_id(self, station_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            if not station_id:
                _, st = self._current_station_locked()
                return copy.deepcopy(st)
            for st in self._stations:
                if st["id"] == station_id:
                    return copy.deepcopy(st)
            return None

    def set_stations(self, raw_stations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        parsed: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(raw_stations[:MAX_STATIONS]):
            if not isinstance(item, Mapping):
                continue
            st = normalize_station(item, index=idx)
            if st is None:
                continue
            if st["id"] in seen_ids:
                st["id"] = f"{st['id']}_{idx}"
            seen_ids.add(st["id"])
            parsed.append(st)
        if not parsed:
            raise ValueError("至少需要保留 1 个有效电台")
        with self._lock:
            self._preferred.clear()
            self._stations = parsed
            if not any(s["id"] == self._station_id for s in self._stations):
                self._station_id = self._stations[0]["id"]
                self._tune_seq += 1
                self._command_seq += 1
            payload = self._payload_locked()
        self._persist()
        self._publish(payload, notify_bus=True)
        return self.snapshot()

    def add_station(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            if len(self._stations) >= MAX_STATIONS:
                raise ValueError(f"最多保存 {MAX_STATIONS} 个电台")
            st = normalize_station(raw, index=len(self._stations))
            if st is None:
                raise ValueError("电台流地址无效（仅支持公网 http/https）")
            existing_ids = {s["id"] for s in self._stations}
            base_id = st["id"]
            n = 1
            while st["id"] in existing_ids:
                n += 1
                st["id"] = f"{base_id}_{n}"
            self._stations.append(st)
            payload = self._payload_locked()
        self._persist()
        self._publish(payload, notify_bus=True)
        return {"added": st, "radio": self.snapshot()}

    def remove_station(self, station_id: str) -> dict[str, Any]:
        with self._lock:
            remaining = [s for s in self._stations if s["id"] != station_id]
            if len(remaining) == len(self._stations):
                raise KeyError(station_id)
            if not remaining:
                raise ValueError("不能删除最后一个电台")
            self._stations = remaining
            self._preferred.pop(station_id, None)
            if self._station_id == station_id:
                self._station_id = self._stations[0]["id"]
                self._tune_seq += 1
                self._command_seq += 1
            payload = self._payload_locked()
        self._persist()
        self._publish(payload, notify_bus=True)
        return self.snapshot()

    def reset_stations(self) -> dict[str, Any]:
        with self._lock:
            self._preferred.clear()
            self._stations = [copy.deepcopy(s) for s in BUILTIN_STATIONS]
            self._station_id = self._stations[0]["id"]
            self._group_filter = "全部"
            self._tune_seq += 1
            self._command_seq += 1
            payload = self._payload_locked()
        self._persist()
        self._publish(payload, notify_bus=True)
        return self.snapshot()

    def import_m3u(self, text: str, *, group: str = "自定义", replace: bool = False) -> dict[str, Any]:
        parsed = parse_m3u(text, default_group=group or "自定义")
        if not parsed:
            raise ValueError("未在 M3U 内容中解析到有效电台地址")
        with self._lock:
            base = [] if replace else list(self._stations)
            seen_urls = {s["url"] for s in base}
            seen_ids = {s["id"] for s in base}
            added = 0
            for st in parsed:
                if len(base) >= MAX_STATIONS:
                    break
                if st["url"] in seen_urls:
                    continue
                if st["id"] in seen_ids:
                    st["id"] = f"{st['id']}_{len(base)}"
                seen_urls.add(st["url"])
                seen_ids.add(st["id"])
                base.append(st)
                added += 1
            self._stations = base
            if replace:
                self._preferred.clear()
            if not any(s["id"] == self._station_id for s in self._stations):
                self._station_id = self._stations[0]["id"]
            payload = self._payload_locked()
        self._persist()
        self._publish(payload, notify_bus=True)
        return {"added": added, "total": len(self._stations), "radio": self.snapshot()}

    def report_player(self, info: Mapping[str, Any]) -> dict[str, Any]:
        """Accept runtime telemetry from the Electron background audio host."""
        persist = False
        with self._lock:
            if info.get("session", self._session) != self._session or not self._playing:
                return self._payload_locked()
            status = str(info.get("status") or "").strip().lower()
            slot = info.get("source")
            station = self._current_station_locked()[1]
            if (status == "playing" and type(slot) is int and 0 <= slot <= len(station["fallback_urls"])
                    and self._preferred.get(self._station_id, 0) != slot):
                self._preferred[self._station_id] = slot
                persist = True
            if status in VALID_PLAYER_STATES:
                self._player_status = status
                if status in ("idle", "error"):
                    self._playing = False
            if "program" in info and isinstance(info["program"], str):
                self._program = info["program"].strip()[:100]
            if "error" in info:
                err = info["error"]
                self._player_error = str(err)[:160] if err else None
            if "signal" in info:
                self._signal = _clamp_int(info["signal"], self._signal, 0, 5)
            payload = self._payload_locked()
        if persist:
            self._persist()
        self._publish(payload, notify_bus=True)
        return payload

    def invoke(self, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        if action == "report_player":
            return self.report_player(p)
        persist = False
        notify_bus = True
        with self._lock:
            if not self._is_enabled_locked():
                raise ValueError("网络收音机能力已禁用")
            self.require_online()
            if action == "toggle":
                self._playing = not self._playing
                self._player_status = "buffering" if self._playing else "idle"
                self._player_error = None
                self._command_seq += 1
            elif action == "play":
                self._playback_key = None
                if isinstance(p.get("id"), str) and any(s["id"] == p["id"] for s in self._stations):
                    if self._station_id != p["id"]:
                        self._station_id = p["id"]
                        self._tune_seq += 1
                        persist = True
                self._playing = True
                self._player_status = "buffering"
                self._player_error = None
                self._command_seq += 1
            elif action in ("pause", "stop"):
                self._playing = False
                self._player_status = "idle"
                self._player_error = None
                self._command_seq += 1
            elif action in ("next", "prev"):
                pool = self._filtered_stations_locked()
                cur_pos = next((i for i, s in enumerate(pool) if s["id"] == self._station_id), 0)
                step = 1 if action == "next" else -1
                nxt = pool[(cur_pos + step) % len(pool)]
                self._station_id = nxt["id"]
                self._program = ""
                self._player_error = None
                self._tune_seq += 1
                self._command_seq += 1
                if self._playing:
                    self._player_status = "buffering"
                persist = True
            elif action == "select":
                sid = p.get("id")
                idx = p.get("index")
                target: dict[str, Any] | None = None
                if isinstance(sid, str):
                    target = next((s for s in self._stations if s["id"] == sid), None)
                elif isinstance(idx, int) and 0 <= idx < len(self._stations):
                    target = self._stations[idx]
                if target is None:
                    raise ValueError("未找到指定电台")
                if target["id"] != self._station_id:
                    self._station_id = target["id"]
                    self._program = ""
                    self._tune_seq += 1
                if p.get("play") is True:
                    self._playback_key = None
                    self._playing = True
                    self._player_status = "buffering"
                elif self._playing:
                    self._player_status = "buffering"
                self._player_error = None
                self._command_seq += 1
                persist = True
            elif action == "next_group":
                groups = self._groups_locked()
                cur = groups.index(self._group_filter) if self._group_filter in groups else 0
                self._group_filter = groups[(cur + 1) % len(groups)]
                pool = self._filtered_stations_locked()
                if pool and not any(s["id"] == self._station_id for s in pool):
                    self._station_id = pool[0]["id"]
                    self._program = ""
                    self._tune_seq += 1
                    self._command_seq += 1
                    if self._playing:
                        self._player_status = "buffering"
                persist = True
            elif action == "set_group":
                grp = str(p.get("group") or "全部").strip()
                groups = self._groups_locked()
                self._group_filter = grp if grp in groups else "全部"
                persist = True
            elif action == "set_volume":
                if "delta" in p:
                    self._volume = _clamp_int(self._volume + int(p["delta"]), self._volume, 0, 100)
                else:
                    self._volume = _clamp_int(p.get("volume"), self._volume, 0, 100)
                if self._volume > 0 and self._muted:
                    self._muted = False
                self._command_seq += 1
                persist = True
            elif action == "toggle_mute":
                self._muted = not self._muted
                self._command_seq += 1
                persist = True
            else:
                raise ValueError(f"radio 不支持动作 {action!r}")
            payload = self._payload_locked()
        if persist:
            self._persist()
        self._publish(payload, notify_bus=notify_bus)
        return payload

    def set_foreground(self, visible: bool) -> None:
        pause_needed = False
        with self._lock:
            leaving = self._foreground and not visible
            self._foreground = visible and self.in_cycle
            if leaving and self._playing and not self._config.get("keep_playing", True):
                self._playing = False
                self._player_status = "idle"
                self._command_seq += 1
                pause_needed = True
            payload = self._payload_locked()
        if pause_needed:
            self._publish(payload, notify_bus=True)


def apply(ctx):
    return ctx.create(RadioProvider, persistent=True, on_change=ctx.changed)
