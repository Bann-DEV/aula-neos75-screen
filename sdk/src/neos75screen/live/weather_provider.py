"""Open-Meteo weather feed provider with geocoding cache, disk cache, stale fallback and backoff."""
from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import math
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._provider_util import (
    finite_float as _finite_float,
    http_get_bytes,
    parse_str,
    read_json_file,
    write_json_atomic,
)
from .capabilities import PollingFeedProvider
from .feeds import FeedHub

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

HTTP_TIMEOUT_S = 8.0
MAX_HTTP_BYTES = 512 * 1024
MAX_CITY_CHARS = 64
REFRESH_INTERVAL_S = 1200.0
BACKOFF_STEPS_S: tuple[float, ...] = (60.0, 120.0, 300.0, 600.0)
GEOCODE_CACHE_TTL_S = 30 * 86400.0

_COORD_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

# WMO 4677 weather codes -> (concise Chinese label, icon in {"sun", "part", "cloud", "rain"}).
_WMO_MAP: dict[int, tuple[str, str]] = {
    0: ("晴", "sun"), 1: ("晴间多云", "part"), 2: ("晴间多云", "part"),
    3: ("多云", "cloud"), 45: ("雾", "cloud"), 48: ("冻雾", "cloud"),
    51: ("毛毛雨", "rain"), 53: ("小雨", "rain"), 55: ("中雨", "rain"),
    56: ("冻雨", "rain"), 57: ("冻雨", "rain"), 61: ("小雨", "rain"),
    63: ("中雨", "rain"), 65: ("大雨", "rain"), 66: ("冻雨", "rain"), 67: ("冻雨", "rain"),
    71: ("降雪", "cloud"), 73: ("降雪", "cloud"), 75: ("暴雪", "cloud"),
    77: ("降雪", "cloud"), 85: ("阵雪", "cloud"), 86: ("暴雪", "cloud"),
    80: ("阵雨", "rain"), 81: ("阵雨", "rain"), 82: ("暴雨", "rain"),
    95: ("雷阵雨", "rain"), 96: ("雷阵雨", "rain"), 99: ("雷阵雨", "rain"),
}


class WeatherError(RuntimeError):
    """Recoverable lookup or forecast parsing failure."""


def map_wmo_code(code: int | float | None) -> tuple[str, str]:
    """Map an Open-Meteo WMO weather code to `(Chinese condition, icon)`."""
    if code is None or isinstance(code, bool):
        return "多云", "cloud"
    try:
        return _WMO_MAP.get(int(round(float(code))), ("多云", "cloud"))
    except (TypeError, ValueError):
        return "多云", "cloud"


def normalize_city_query(raw: str) -> str:
    return re.sub(r"\s+", " ", raw.strip())


def parse_coordinates(query: str) -> tuple[float, float] | None:
    """Parse a `'lat,lon'` query string into `(lat, lon)` if valid, else `None`."""
    match = _COORD_RE.match(query)
    if not match:
        return None
    try:
        lat, lon = float(match.group(1)), float(match.group(2))
    except ValueError:
        return None
    if math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
        return lat, lon
    return None


def _query_digest(query: str) -> str:
    return hashlib.sha256(normalize_city_query(query).lower().encode("utf-8")).hexdigest()[:24]


def _default_http_fetch(url: str) -> bytes:
    return http_get_bytes(
        url, timeout=HTTP_TIMEOUT_S, max_bytes=MAX_HTTP_BYTES,
        accept="application/json", error_cls=WeatherError, label="天气服务",
    )


def parse_forecast_payload(payload: Mapping[str, Any], display_city: str, *, wall_now: float) -> dict[str, Any]:
    """Convert an Open-Meteo forecast JSON payload into the `weather` feed value shape."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("current"), Mapping):
        raise WeatherError("天气数据缺少 current 字段")
    current = payload["current"]
    temp = _finite_float(current.get("temperature_2m"))
    if temp is None:
        raise WeatherError("天气数据缺少当前温度")
    feels = _finite_float(current.get("apparent_temperature"), temp)
    assert feels is not None
    condition, icon = map_wmo_code(current.get("weather_code"))

    current_time = str(current.get("time") or "").strip()
    updated = current_hour_iso = current_date = ""
    if "T" in current_time:
        date_part, time_part = current_time.split("T", 1)
        current_date, hhmm = date_part[:10], time_part[:5]
        if len(hhmm) == 5 and hhmm[2] == ":":
            updated, current_hour_iso = hhmm, f"{current_date}T{hhmm[:2]}:00"
    if not updated:
        updated = _dt.datetime.fromtimestamp(wall_now).strftime("%H:%M")

    hours: list[dict[str, Any]] = []
    hourly = payload.get("hourly")
    if isinstance(hourly, Mapping) and isinstance(hourly.get("time"), list) and isinstance(hourly.get("temperature_2m"), list):
        pairs = [
            (str(t or "").strip(), round(v, 1))
            for t, raw_v in zip(hourly["time"], hourly["temperature_2m"])
            if str(t or "").strip() and (v := _finite_float(raw_v)) is not None
        ]
        if pairs:
            start_idx = next(
                (i for i, (t_str, _) in enumerate(pairs) if t_str >= current_hour_iso),
                max(0, len(pairs) - 6),
            ) if current_hour_iso else 0
            selected = pairs[start_idx : start_idx + 6]
            if len(selected) < 6 and len(pairs) >= 6:
                selected = pairs[-6:]
            hours = [
                {"time": t_str.split("T", 1)[1][:5] if "T" in t_str else t_str[:5], "temp": v_num}
                for t_str, v_num in selected
            ]
    if not hours:
        hours = [{"time": updated, "temp": round(temp, 1)}]

    high = low = None
    daily = payload.get("daily")
    if isinstance(daily, Mapping):
        d_times = daily.get("time")
        day_idx = next(
            (i for i, item in enumerate(d_times) if str(item or "")[:10] == current_date), 0
        ) if isinstance(d_times, list) and current_date else 0
        if isinstance(daily.get("temperature_2m_max"), list) and day_idx < len(daily["temperature_2m_max"]):
            high = _finite_float(daily["temperature_2m_max"][day_idx])
        if isinstance(daily.get("temperature_2m_min"), list) and day_idx < len(daily["temperature_2m_min"]):
            low = _finite_float(daily["temperature_2m_min"][day_idx])

    temps = [temp, *(h["temp"] for h in hours)]
    return {
        "city": display_city[:MAX_CITY_CHARS],
        "condition": condition,
        "icon": icon,
        "temp": round(temp, 1),
        "feels": round(feels, 1),
        "low": round(low if low is not None else min(temps), 1),
        "high": round(high if high is not None else max(temps), 1),
        "updated": updated,
        "hours": hours,
    }


@dataclass
class _TopicSchedule:
    query: str = ""
    next_due: float = 0.0
    failures: int = 0
    state: str = "empty"
    error: str | None = None


class WeatherProvider(PollingFeedProvider):
    """Demand-driven Open-Meteo weather provider with geocoding & disk cache."""

    name = "weather"
    title = "逐时天气"
    description = "按城市定时拉取免费天气与未来 6 小时温度曲线，断网自动回退缓存。"
    topic_prefix = "weather"
    opt_in = False
    privacy_sensitive = False
    _worker_name = "neos75-weather"
    _worker_max_wait = 60.0

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        fetcher: Callable[[str], Any] | None = None,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log, now=now, wall=wall)
        self._fetcher: Callable[[str], Any] = fetcher or _default_http_fetch
        self._schedules: dict[str, _TopicSchedule] = {}
        self._published_topics: set[str] = set()
        self._geo_cache: dict[str, dict[str, Any]] = {}
        self._forecast_cache: dict[str, dict[str, Any]] = {}

    def default_config(self) -> dict[str, Any]:
        return {"enabled": True, "city": "香港"}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        if "city" in raw:
            raw_city = parse_str(raw, "city", cfg["city"], strip=False)
            if _CTRL_RE.search(raw_city):
                raise ValueError("city 不能包含控制字符")
            city = normalize_city_query(raw_city)
            if len(city) > MAX_CITY_CHARS:
                raise ValueError(f"城市名称不能超过 {MAX_CITY_CHARS} 个字符")
            cfg["city"] = city
        return cfg

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        to_clear: list[tuple[str, str]] = []
        should_wake = False
        with self._lock:
            prev_enabled = self._is_enabled_locked()
            prev_city = str(self._config.get("city", ""))
            self._config = dict(validated)
            self._generation += 1
            enabled, city = self._is_enabled_locked(), str(self._config.get("city", ""))

            if not enabled:
                self._state, self._error = "disabled", None
                topics = set(self._active_keys) | set(self._published_topics) | {"weather"}
                to_clear = [(topic, "disabled") for topic in sorted(topics)]
                self._schedules.clear()
                should_wake = True
            else:
                if not prev_enabled and self._state == "disabled":
                    self._state, self._error = "idle", None
                    for key in self._active_keys:
                        self._schedules[key] = _TopicSchedule(query=self._resolve_query_locked(key))
                    should_wake = bool(self._active_keys)
                if city != prev_city:
                    if not city:
                        if "weather" in self._schedules:
                            self._schedules["weather"] = _TopicSchedule(query="", state="empty")
                        if "weather" in self._active_keys or "weather" in self._published_topics:
                            to_clear.append(("weather", "empty"))
                    elif "weather" in self._active_keys:
                        self._schedules["weather"] = _TopicSchedule(query=city)
                        should_wake = True
                    self._recompute_status_locked()
                if self._active_keys and not self._closed:
                    self._ensure_worker_locked()

        for topic, state in to_clear:
            self.hub.clear_provider(topic, state=state)
        if should_wake:
            self._wake.set()

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        to_clear: list[str] = []
        should_wake = False
        with self._lock:
            enabled, _, matched = self._sync_cycle_locked(cycle_keys)
            if not enabled:
                self._schedules.clear()
                should_wake = True
            else:
                removed = (set(self._schedules) | set(self._published_topics)) - matched
                if removed:
                    self._generation += 1
                    for stale_key in removed:
                        self._schedules.pop(stale_key, None)
                        self._published_topics.discard(stale_key)
                        to_clear.append(stale_key)
                should_wake = bool(removed) or not matched
                self._recompute_status_locked()

        for topic in sorted(to_clear):
            self.hub.clear_provider(topic, state="empty")
        if should_wake:
            self._wake.set()

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        to_clear_empty: list[str] = []
        should_wake = False
        with self._lock:
            enabled, _, matched = self._sync_active_locked(active_keys)
            if not enabled:
                self._schedules.clear()
                should_wake = True
            else:
                for stale_key in list(self._schedules):
                    if stale_key not in matched:
                        self._schedules.pop(stale_key, None)
                for key in matched:
                    query = self._resolve_query_locked(key)
                    sched = self._schedules.get(key)
                    if sched is None or sched.query != query:
                        self._schedules[key] = _TopicSchedule(query=query)
                        if not query:
                            to_clear_empty.append(key)
                        else:
                            should_wake = True
                if matched and not self._closed:
                    if any(s.query for s in self._schedules.values()):
                        self._ensure_worker_locked()
                        should_wake = True
                else:
                    should_wake = True
                self._recompute_status_locked()

        for topic in to_clear_empty:
            self.hub.clear_provider(topic, state="empty")
        if should_wake:
            self._wake.set()

    def refresh(self) -> None:
        """Immediately refresh subscribed weather topics (or default `"weather"` when idle)."""
        with self._lock:
            if self._closed or not self._is_enabled_locked():
                return
            targets = set(self._active_keys) or {"weather"}
            for key in targets:
                query = self._resolve_query_locked(key)
                sched = self._schedules.get(key)
                if sched is None or sched.query != query:
                    self._schedules[key] = _TopicSchedule(query=query)
                else:
                    sched.next_due = 0.0
        self.poll_due(force=True, topics=targets)
        self._wake.set()

    def next_due_at(self, topic: str) -> float | None:
        with self._lock:
            sched = self._schedules.get(topic)
            return sched.next_due if sched is not None else None

    def _worker_step(self) -> None:
        self.poll_due(force=False)

    def _worker_next_wait_locked(self) -> float:
        due_times = [s.next_due for k, s in self._schedules.items() if k in self._active_keys and s.query]
        return (min(due_times) - self._now()) if due_times else self._worker_max_wait

    def poll_due(self, *, force: bool = False, topics: set[str] | None = None) -> None:
        """Poll any due weather topics without holding `self._lock` during network I/O."""
        with self._io_lock:
            with self._lock:
                if self._closed or not self._is_enabled_locked():
                    return
                now_mono, gen = self._now(), self._generation
                keys = sorted(topics if topics is not None else self._active_keys)
                work: list[tuple[str, str]] = []
                empty_topics: list[str] = []
                for key in keys:
                    query = self._resolve_query_locked(key)
                    sched = self._schedules.setdefault(key, _TopicSchedule(query=query))
                    if sched.query != query:
                        sched.query, sched.next_due, sched.failures = query, 0.0, 0
                    if not query:
                        sched.state, sched.error = "empty", None
                        empty_topics.append(key)
                    elif force or now_mono >= sched.next_due:
                        work.append((key, query))

            for topic in empty_topics:
                self.hub.clear_provider(topic, state="empty")
                with self._lock:
                    self._published_topics.add(topic)
                    self._recompute_status_locked()

            for topic, query in work:
                self._poll_one(topic, query, generation=gen, force=force, require_active=(topics is None and not force))

    def _poll_one(
        self,
        topic: str,
        query: str,
        *,
        generation: int,
        force: bool,
        require_active: bool = False,
    ) -> None:
        now_mono, now_wall = self._now(), self._wall()
        if not force:
            cached = self._load_forecast_cache(query)
            if cached is not None and 0.0 <= (age := now_wall - cached["updated_at"]) < REFRESH_INTERVAL_S:
                if self._commit_result(
                    topic, query, generation=generation, value=cached["value"], state="ready",
                    updated_at=cached["updated_at"], error=None, next_due=now_mono + max(1.0, REFRESH_INTERVAL_S - age),
                    failures=0, require_active=require_active,
                ):
                    return

        try:
            value = self._fetch_weather(query, wall_now=now_wall)
            self._save_forecast_cache(query, value, now_wall)
            self._commit_result(
                topic, query, generation=generation, value=value, state="ready",
                updated_at=now_wall, error=None, next_due=self._now() + REFRESH_INTERVAL_S,
                failures=0, require_active=require_active,
            )
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc) or exc.__class__.__name__
            self.log(f"weather fetch failed for {topic!r}: {err_msg}")
            with self._lock:
                failures = self._schedules.get(topic, _TopicSchedule()).failures + 1
            next_due = self._now() + BACKOFF_STEPS_S[min(failures - 1, len(BACKOFF_STEPS_S) - 1)]
            cached = self._load_forecast_cache(query)
            self._commit_result(
                topic, query, generation=generation,
                value=cached["value"] if cached is not None else None,
                state="stale" if cached is not None else "error",
                updated_at=cached["updated_at"] if cached is not None else None,
                error=err_msg, next_due=next_due, failures=failures, require_active=require_active,
            )

    def _commit_result(
        self,
        topic: str,
        query: str,
        *,
        generation: int,
        value: dict[str, Any] | None,
        state: str,
        updated_at: float | None,
        error: str | None,
        next_due: float,
        failures: int,
        require_active: bool = False,
    ) -> bool:
        with self._lock:
            if self._closed or not self._is_enabled_locked():
                return False
            if require_active and topic not in self._active_keys:
                return False
            if self._generation != generation and self._resolve_query_locked(topic) != query:
                return False
            sched = self._schedules.setdefault(topic, _TopicSchedule(query=query))
            sched.query, sched.next_due, sched.failures, sched.state, sched.error = query, next_due, failures, state, error
            self._published_topics.add(topic)
            self._recompute_status_locked()

        if value is None:
            self.hub.clear_provider(topic, state=state, error=error)
        else:
            self.hub.publish_provider(topic, value, state=state, stale=(state == "stale"), updated_at=updated_at, error=error)
        return True

    def _resolve_query_locked(self, source_key: str) -> str:
        if source_key.startswith("weather:"):
            override = normalize_city_query(source_key[len("weather:") :])
            if override and not _CTRL_RE.search(override):
                return override[:MAX_CITY_CHARS]
        return normalize_city_query(str(self._config.get("city", ""))) if self.matches(source_key) else ""

    def _recompute_status_locked(self) -> None:
        if not self._is_enabled_locked():
            self._state, self._error = "disabled", None
            return
        relevant = [self._schedules[k] for k in self._active_keys if k in self._schedules]
        if not relevant and "weather" in self._schedules:
            relevant = [self._schedules["weather"]]
        if not relevant:
            self._state = "empty" if not normalize_city_query(str(self._config.get("city", ""))) else "idle"
            self._error = None
            return
        states = {s.state for s in relevant}
        first_err = next((s.error for s in relevant if s.error), None)
        if "ready" in states:
            self._state, self._error = "ready", first_err
        elif "stale" in states:
            self._state, self._error = "stale", first_err
        elif "error" in states:
            self._state, self._error = "error", first_err or "天气获取失败"
        else:
            self._state, self._error = ("empty" if all(not s.query for s in relevant) else "idle"), None

    # --- Open-Meteo fetching & caching -----------------------------------------------------------

    def _fetch_json(self, url: str) -> Any:
        raw = self._fetcher(url)
        if isinstance(raw, (bytes, str)):
            try:
                return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            except (UnicodeDecodeError, ValueError) as exc:
                raise WeatherError("天气 JSON 解码失败") from exc
        return raw

    def _geocode(self, query: str) -> tuple[float, float, str]:
        coords = parse_coordinates(query)
        if coords is not None:
            return coords[0], coords[1], f"{coords[0]:g}, {coords[1]:g}"
        cached = self._load_geo_cache(query)
        if cached is not None:
            return float(cached["lat"]), float(cached["lon"]), str(cached["name"])

        params = urllib.parse.urlencode({"name": query, "count": 1, "language": "zh", "format": "json"})
        data = self._fetch_json(f"{GEOCODING_URL}?{params}")
        results = data.get("results") if isinstance(data, Mapping) else None
        if not isinstance(results, list) or not results or not isinstance(results[0], Mapping):
            raise WeatherError(f"未找到城市：{query}")
        first = results[0]
        lat, lon = _finite_float(first.get("latitude")), _finite_float(first.get("longitude"))
        if lat is None or lon is None:
            raise WeatherError(f"城市坐标无效：{query}")
        display_name = normalize_city_query(str(first.get("name") or query)) or query
        self._save_geo_cache(query, display_name, lat, lon)
        return lat, lon, display_name

    def _fetch_weather(self, query: str, *, wall_now: float) -> dict[str, Any]:
        lat, lon, display_city = self._geocode(query)
        params = urllib.parse.urlencode({
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "current": "temperature_2m,apparent_temperature,weather_code",
            "hourly": "temperature_2m",
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": "auto",
            "forecast_days": 2,
        })
        return parse_forecast_payload(self._fetch_json(f"{FORECAST_URL}?{params}"), display_city, wall_now=wall_now)

    def _cache_path(self, prefix: str, query: str) -> Path | None:
        return (Path(self.cache_root) / "weather" / f"{prefix}_{_query_digest(query)}.json") if self.cache_root is not None else None

    def _load_geo_cache(self, query: str) -> dict[str, Any] | None:
        key = normalize_city_query(query).lower()
        entry = self._geo_cache.get(key)
        if entry is None:
            disk = read_json_file(self._cache_path("geo", query))
            if isinstance(disk, dict) and _finite_float(disk.get("lat")) is not None and _finite_float(disk.get("lon")) is not None:
                entry = self._geo_cache[key] = disk
        if entry is None:
            return None
        cached_at = _finite_float(entry.get("cached_at"), 0.0) or 0.0
        return None if cached_at > 0.0 and (self._wall() - cached_at) > GEOCODE_CACHE_TTL_S else entry

    def _save_geo_cache(self, query: str, name: str, lat: float, lon: float) -> None:
        key = normalize_city_query(query).lower()
        entry = {"query": key, "name": name, "lat": lat, "lon": lon, "cached_at": self._wall()}
        self._geo_cache[key] = entry
        write_json_atomic(self._cache_path("geo", query), entry, prefix=".weather.", log=self.log, label="weather cache")

    def _load_forecast_cache(self, query: str) -> dict[str, Any] | None:
        key = normalize_city_query(query).lower()
        entry = self._forecast_cache.get(key)
        if entry is None:
            disk = read_json_file(self._cache_path("fc", query))
            if isinstance(disk, dict) and isinstance(disk.get("value"), dict) and _finite_float(disk.get("updated_at")) is not None:
                entry = self._forecast_cache[key] = {"value": copy.deepcopy(disk["value"]), "updated_at": float(disk["updated_at"])}
        return {"value": copy.deepcopy(entry["value"]), "updated_at": float(entry["updated_at"])} if entry is not None else None

    def _save_forecast_cache(self, query: str, value: Mapping[str, Any], updated_at: float) -> None:
        key = normalize_city_query(query).lower()
        entry = {"query": key, "value": copy.deepcopy(dict(value)), "updated_at": float(updated_at)}
        self._forecast_cache[key] = entry
        write_json_atomic(self._cache_path("fc", query), entry, prefix=".weather.", log=self.log, label="weather cache")


def apply(ctx):
    return ctx.create(WeatherProvider)
