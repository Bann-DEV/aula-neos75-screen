"""Offline deterministic tests for WeatherProvider and CalendarProvider."""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from neos75screen.live import capabilities, feeds as feeds_mod
from neos75screen.live.calendar_provider import (
    CalendarProvider,
    build_calendar_payload,
    parse_ics_duration,
    parse_ics_events,
    unescape_ics_text,
    unfold_ics_lines,
)
from neos75screen.live.weather_provider import (
    WeatherProvider,
    map_wmo_code,
    parse_coordinates,
)


def _sample_forecast(
    *,
    current_time: str = "2026-12-13T16:15",
    temp: float = 21.3,
    feels: float = 20.1,
    code: int = 2,
    high: float = 23.4,
    low: float = 16.8,
) -> dict[str, Any]:
    base = dt.datetime(2026, 12, 13, 0, 0)
    times = [(base + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(48)]
    temps = [round(17.0 + (h % 12) * 0.5, 1) for h in range(48)]
    return {
        "latitude": 22.25,
        "longitude": 114.125,
        "timezone": "Asia/Hong_Kong",
        "current": {
            "time": current_time,
            "temperature_2m": temp,
            "apparent_temperature": feels,
            "weather_code": code,
        },
        "hourly": {
            "time": times,
            "temperature_2m": temps,
        },
        "daily": {
            "time": ["2026-12-13", "2026-12-14"],
            "temperature_2m_max": [high, 22.0],
            "temperature_2m_min": [low, 17.5],
        },
    }


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


# --- WeatherProvider tests -----------------------------------------------------------------------

def test_weather_wmo_mapping_and_coordinates() -> None:
    valid_icons = {"sun", "part", "cloud", "rain"}
    expectations = {
        0: ("晴", "sun"),
        1: ("晴间多云", "part"),
        2: ("晴间多云", "part"),
        3: ("多云", "cloud"),
        45: ("雾", "cloud"),
        61: ("小雨", "rain"),
        63: ("中雨", "rain"),
        95: ("雷阵雨", "rain"),
        71: ("降雪", "cloud"),
        73: ("降雪", "cloud"),
    }
    for code, expected in expectations.items():
        cond, icon = map_wmo_code(code)
        assert (cond, icon) == expected
        assert icon in valid_icons

    for edge in (None, True, "bad", 999):
        cond, icon = map_wmo_code(edge)  # type: ignore[arg-type]
        assert cond and icon in valid_icons

    assert parse_coordinates("22.3,114.2") == (22.3, 114.2)
    assert parse_coordinates(" -33.87 , 151.21 ") == (-33.87, 151.21)
    assert parse_coordinates("91.0, 114.2") is None
    assert parse_coordinates("22.3, 181.0") is None
    assert parse_coordinates("香港") is None


def test_weather_config_validation() -> None:
    hub = feeds_mod.FeedHub()
    provider = WeatherProvider(hub)
    try:
        assert provider.default_config() == {"enabled": True, "city": "香港"}
        assert provider.validate_config({"city": "  香港   "}) == {"enabled": True, "city": "香港"}
        assert provider.validate_config({"city": ""}) == {"enabled": True, "city": ""}
        assert provider.validate_config({"city": "a" * 64})["city"] == "a" * 64

        for bad in (
            {"enabled": "yes"},
            {"city": 123},
            {"city": "香港\n换行"},
            {"city": "x" * 65},
            {"unknown": 1},
        ):
            with pytest.raises(ValueError):
                provider.validate_config(bad)
    finally:
        provider.close()


def test_weather_empty_city_makes_zero_network_calls(tmp_path: Path) -> None:
    calls: list[str] = []

    def fail_if_called(url: str) -> dict[str, Any]:
        calls.append(url)
        raise AssertionError(f"unexpected network call: {url}")

    hub = feeds_mod.FeedHub()
    provider = WeatherProvider(hub, cache_root=tmp_path, fetcher=fail_if_called)
    try:
        provider.configure({"enabled": True, "city": ""})
        provider.sync_subscriptions({"weather"})
        provider.poll_due()
        provider.refresh()

        assert calls == []
        env = hub.get("weather")
        assert env["state"] == "empty"
        assert env["value"] is None
        assert provider.status()["state"] == "empty"
    finally:
        provider.close()


def test_weather_geocode_cache_and_midnight_hourly_slice(tmp_path: Path) -> None:
    now = [100.0]
    wall = [1797171300.0]
    geo_calls: list[str] = []
    fc_calls: list[str] = []

    def fake_fetch(url: str) -> dict[str, Any]:
        if "geocoding-api.open-meteo.com" in url:
            geo_calls.append(url)
            return {
                "results": [
                    {"name": "香港", "latitude": 22.2783, "longitude": 114.1747, "timezone": "Asia/Hong_Kong"}
                ]
            }
        fc_calls.append(url)
        return _sample_forecast(current_time="2026-12-13T22:15", temp=21.3, feels=20.1, code=2)

    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider = WeatherProvider(
        hub,
        cache_root=tmp_path,
        fetcher=fake_fetch,
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider.configure({"enabled": True, "city": "香港"})
        provider.refresh()

        assert len(geo_calls) == 1
        assert len(fc_calls) == 1
        env = hub.get("weather")
        assert env["state"] == "ready"
        val = env["value"]
        assert val["city"] == "香港"
        assert val["condition"] == "晴间多云"
        assert val["icon"] == "part"
        assert val["temp"] == 21.3
        assert val["feels"] == 20.1
        assert val["high"] == 23.4
        assert val["low"] == 16.8
        assert val["updated"] == "22:15"
        assert [h["time"] for h in val["hours"]] == ["22:00", "23:00", "00:00", "01:00", "02:00", "03:00"]
        assert len(val["hours"]) == 6

        # Forced refresh reuses in-memory geocode cache.
        provider.refresh()
        assert len(geo_calls) == 1
        assert len(fc_calls) == 2
    finally:
        provider.close()

    # Brand new provider instance sharing cache_root reuses disk geocode cache too!
    hub2 = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider2 = WeatherProvider(
        hub2,
        cache_root=tmp_path,
        fetcher=fake_fetch,
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider2.configure({"enabled": True, "city": "香港"})
        provider2.refresh()
        assert len(geo_calls) == 1  # still 1 — loaded from disk geocode cache!
        assert len(fc_calls) == 3
        assert hub2.get("weather")["state"] == "ready"
    finally:
        provider2.close()


def test_weather_parameterized_city_and_coordinate_pair(tmp_path: Path) -> None:
    geo_queries: list[str] = []
    fc_urls: list[str] = []

    def fake_fetch(url: str) -> dict[str, Any]:
        parsed = urllib.parse.urlsplit(url)
        qs = urllib.parse.parse_qs(parsed.query)
        if "geocoding-api.open-meteo.com" in url:
            name = qs["name"][0]
            geo_queries.append(name)
            if name.lower() == "tokyo":
                return {"results": [{"name": "东京", "latitude": 35.6895, "longitude": 139.6917}]}
            return {"results": [{"name": "香港", "latitude": 22.2783, "longitude": 114.1747}]}
        fc_urls.append(url)
        lat = float(qs["latitude"][0])
        if lat > 30:
            return _sample_forecast(current_time="2026-12-13T17:00", temp=12.0, feels=10.5, code=0, high=14.0, low=7.0)
        return _sample_forecast(current_time="2026-12-13T16:00", temp=21.0, feels=20.0, code=61, high=23.0, low=17.0)

    hub = feeds_mod.FeedHub()
    provider = WeatherProvider(hub, cache_root=tmp_path, fetcher=fake_fetch)
    try:
        provider.configure({"enabled": True, "city": "香港"})
        provider.poll_due(force=True, topics={"weather", "weather:tokyo", "weather:22.3,114.2"})

        assert sorted(q.lower() for q in geo_queries) == ["tokyo", "香港"]
        assert len(fc_urls) == 3
        assert any("latitude=22.3000" in u and "longitude=114.2000" in u for u in fc_urls)

        assert hub.get("weather")["value"]["city"] == "香港"
        assert hub.get("weather:tokyo")["value"]["city"] == "东京"
        assert hub.get("weather:tokyo")["value"]["icon"] == "sun"
        assert hub.get("weather:22.3,114.2")["value"]["city"] == "22.3, 114.2"
        assert hub.get("weather:22.3,114.2")["value"]["icon"] == "rain"

        # Emptying default city clears "weather" without clearing parameterized "weather:tokyo".
        provider.configure({"enabled": True, "city": ""})
        assert hub.get("weather")["state"] == "empty"
        assert hub.get("weather:tokyo")["state"] == "ready"
    finally:
        provider.close()


def test_weather_stale_disk_cache_fallback_and_backoff(tmp_path: Path) -> None:
    now = [1000.0]
    wall = [1797150000.0]
    should_fail = [False]
    fc_calls = [0]

    def fake_fetch(url: str) -> dict[str, Any]:
        if "geocoding-api.open-meteo.com" in url:
            return {"results": [{"name": "香港", "latitude": 22.2783, "longitude": 114.1747}]}
        fc_calls[0] += 1
        if should_fail[0]:
            raise OSError("network offline")
        return _sample_forecast(current_time="2026-12-13T16:00", temp=21.0, feels=20.0, code=2)

    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider = WeatherProvider(
        hub,
        cache_root=tmp_path,
        fetcher=fake_fetch,
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider.configure({"enabled": True, "city": "香港"})
        provider.poll_due(force=True, topics={"weather"})
        assert hub.get("weather")["state"] == "ready"
        assert provider.next_due_at("weather") == pytest.approx(1000.0 + 1200.0)

        # Advance 20 minutes and fail repeatedly -> stale fallback + backoff 60 -> 120 -> 300 -> 600 -> 600.
        should_fail[0] = True
        now[0] += 1200.0
        wall[0] += 1200.0
        for expected_backoff in (60.0, 120.0, 300.0, 600.0, 600.0):
            provider.poll_due(force=False, topics={"weather"})
            env = hub.get("weather")
            assert env["state"] == "stale"
            assert env["value"]["city"] == "香港"
            assert env["value"]["temp"] == 21.0
            assert provider.status()["state"] == "stale"
            assert provider.next_due_at("weather") == pytest.approx(now[0] + expected_backoff)
            # Before backoff expires, poll_due(force=False) must NOT re-fetch.
            before = fc_calls[0]
            now[0] += expected_backoff - 1.0
            wall[0] += expected_backoff - 1.0
            provider.poll_due(force=False, topics={"weather"})
            assert fc_calls[0] == before
            now[0] += 1.0
            wall[0] += 1.0

        # Recovery restores ready state and 1200s refresh interval.
        should_fail[0] = False
        provider.poll_due(force=False, topics={"weather"})
        assert hub.get("weather")["state"] == "ready"
        assert provider.status()["state"] == "ready"
        assert provider.status()["error"] is None
        assert provider.next_due_at("weather") == pytest.approx(now[0] + 1200.0)
    finally:
        provider.close()

    # Cold-start provider with offline network still recovers cached value from disk as stale!
    should_fail[0] = True
    now[0] += 3600.0
    wall[0] += 3600.0
    hub2 = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider2 = WeatherProvider(
        hub2,
        cache_root=tmp_path,
        fetcher=fake_fetch,
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider2.configure({"enabled": True, "city": "香港"})
        provider2.poll_due(force=False, topics={"weather"})
        env2 = hub2.get("weather")
        assert env2["state"] == "stale"
        assert env2["value"]["city"] == "香港"
        assert env2["value"]["temp"] == 21.0
    finally:
        provider2.close()


def test_weather_sync_subscriptions_nonblocking_and_worker_exit(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_fetch(url: str) -> dict[str, Any]:
        started.set()
        release.wait(timeout=3.0)
        if "geocoding-api.open-meteo.com" in url:
            return {"results": [{"name": "香港", "latitude": 22.2783, "longitude": 114.1747}]}
        return _sample_forecast()

    hub = feeds_mod.FeedHub()
    provider = WeatherProvider(hub, cache_root=tmp_path, fetcher=slow_fetch)
    try:
        t0 = time.monotonic()
        provider.sync_subscriptions({"weather"})
        elapsed = time.monotonic() - t0
        assert elapsed < 0.25, "sync_subscriptions must never block on network I/O"
        assert started.wait(timeout=1.5)
        release.set()
        assert _wait_until(lambda: hub.get("weather")["state"] == "ready", timeout=2.0)

        # Unsubscribing exits the background worker cleanly.
        provider.sync_subscriptions(set())
        assert _wait_until(lambda: provider._thread is None or not provider._thread.is_alive(), timeout=2.0)
    finally:
        release.set()
        provider.close()


# --- CalendarProvider & RFC 5545 .ics parser tests -----------------------------------------------

def test_calendar_config_validation() -> None:
    hub = feeds_mod.FeedHub()
    provider = CalendarProvider(hub, system_reader=lambda _s, _e: {"status": "unavailable", "events": []})
    try:
        assert provider.default_config() == {
            "enabled": True,
            "source": "auto",
            "ics_url": "",
            "ics_path": "",
        }
        assert provider.validate_config({"source": "SYSTEM"})["source"] == "system"
        assert provider.validate_config({"ics_url": "https://cal.example.com/a.ics"})["ics_url"] == "https://cal.example.com/a.ics"

        for bad in (
            {"enabled": 1},
            {"source": "google"},
            {"ics_url": "file:///etc/passwd"},
            {"ics_url": "ftp://example.com/cal.ics"},
            {"ics_url": "https://example.com/a b.ics"},
            {"ics_url": "https://example.com/a\n.ics"},
            {"ics_url": "https://"},
            {"ics_path": "C:\\bad\x00.ics"},
            {"unknown": True},
        ):
            with pytest.raises(ValueError):
                provider.validate_config(bad)
    finally:
        provider.close()


def test_ics_unfolding_escaping_timezones_allday_duration_and_valarm() -> None:
    raw = (
        "\ufeffBEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VTIMEZONE\r\n"
        "TZID:Custom/HalfHour\r\n"
        "BEGIN:STANDARD\r\n"
        "TZOFFSETTO:+0530\r\n"
        "END:STANDARD\r\n"
        "END:VTIMEZONE\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:ev-folded\r\n"
        "DTSTART;TZID=Asia/Shanghai:20261213T160000\r\n"
        "DURATION:PT45M\r\n"
        "SUMMARY:冬季新品\\,设计\r\n"
        " 评审\\;第二轮\\n附\\\\n说明\r\n"
        "LOCATION:北岸\r\n"
        "\t会议室\r\n"
        "BEGIN:VALARM\r\n"
        "ACTION:DISPLAY\r\n"
        "SUMMARY:SHOULD NOT OVERWRITE\r\n"
        "DURATION:PT5M\r\n"
        "END:VALARM\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:ev-utc\r\n"
        "DTSTART:20261213T090000Z\r\n"
        "DTEND:20261213T103000Z\r\n"
        "SUMMARY:UTC 同步会\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:ev-custom-tz\r\n"
        "DTSTART;TZID=Custom/HalfHour:20261213T143000\r\n"
        "DURATION:PT30M\r\n"
        "SUMMARY:自定义时区会议\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:ev-allday\r\n"
        "DTSTART;VALUE=DATE:20261214\r\n"
        "DTEND;VALUE=DATE:20261216\r\n"
        "SUMMARY:两日出差\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    unfolded = unfold_ics_lines(raw)
    assert any("SUMMARY:冬季新品\\,设计评审\\;第二轮\\n附\\\\n说明" == line for line in unfolded)
    assert any("LOCATION:北岸会议室" == line for line in unfolded)
    assert unescape_ics_text(r"A\,B\;C\nD\\nE") == "A,B;C\nD\\nE"
    assert parse_ics_duration("PT45M") == dt.timedelta(minutes=45)
    assert parse_ics_duration("P1DT2H30M") == dt.timedelta(days=1, hours=2, minutes=30)

    tz_sh = dt.timezone(dt.timedelta(hours=8))
    now_dt = dt.datetime(2026, 12, 13, 15, 0, 0, tzinfo=tz_sh)
    events = parse_ics_events(
        raw,
        dt.datetime(2026, 11, 1, 0, 0, tzinfo=tz_sh),
        dt.datetime(2027, 1, 31, 23, 59, 59, tzinfo=tz_sh),
        local_tz=tz_sh,
    )
    by_title = {e.title: e for e in events}
    assert "SHOULD NOT OVERWRITE" not in by_title

    folded = by_title["冬季新品,设计评审;第二轮 附\\n说明"]
    assert folded.place == "北岸会议室"
    assert folded.end - folded.start == dt.timedelta(minutes=45)
    assert folded.start == dt.datetime(2026, 12, 13, 16, 0, tzinfo=tz_sh)

    utc_ev = by_title["UTC 同步会"]
    assert utc_ev.start.astimezone(tz_sh) == dt.datetime(2026, 12, 13, 17, 0, tzinfo=tz_sh)
    assert utc_ev.end - utc_ev.start == dt.timedelta(minutes=90)

    custom_ev = by_title["自定义时区会议"]
    assert custom_ev.start.astimezone(dt.timezone.utc) == dt.datetime(2026, 12, 13, 9, 0, tzinfo=dt.timezone.utc)

    payload = build_calendar_payload(events, now_dt, source="ics")
    # Multi-day all-day event Dec 14..16 (exclusive) marks Dec 14 and Dec 15, NOT Dec 16.
    assert "2026-12-13" in payload["days"]
    assert "2026-12-14" in payload["days"]
    assert "2026-12-15" in payload["days"]
    assert "2026-12-16" not in payload["days"]
    # All-day event minutes is 0 so UI doesn't display "2880 分钟".
    allday_item = next(item for item in payload["items"] if item["title"] == "两日出差")
    assert allday_item["minutes"] == 0


def test_ics_rrule_exdate_cancelled_and_recurrence_id() -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            # 1) DAILY interval=2 count=4: Dec 13, 15, 17, 19; EXDATE Dec 15; RECURRENCE-ID moves Dec 17 -> 11:00;
            #    RECURRENCE-ID cancels Dec 19.
            "BEGIN:VEVENT",
            "UID:series-daily",
            "DTSTART;TZID=Asia/Shanghai:20261213T090000",
            "DURATION:PT30M",
            "SUMMARY:晨会",
            "RRULE:FREQ=DAILY;INTERVAL=2;COUNT=4",
            "EXDATE:20261215T010000Z",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:series-daily",
            "RECURRENCE-ID;TZID=Asia/Shanghai:20261217T090000",
            "DTSTART;TZID=Asia/Shanghai:20261217T110000",
            "DURATION:PT60M",
            "SUMMARY:改期晨会",
            "LOCATION:大会议室",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:series-daily",
            "RECURRENCE-ID;TZID=Asia/Shanghai:20261219T090000",
            "DTSTART;TZID=Asia/Shanghai:20261219T090000",
            "STATUS:CANCELLED",
            "SUMMARY:晨会",
            "END:VEVENT",
            # 2) WEEKLY BYDAY=MO,WE,FR UNTIL Dec 18 (Dec 14 Mon, Dec 16 Wed, Dec 18 Fri)
            "BEGIN:VEVENT",
            "UID:series-weekly",
            "DTSTART;TZID=Asia/Shanghai:20261214T140000",
            "DURATION:PT45M",
            "SUMMARY:周例会",
            "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20261218T235959Z",
            "END:VEVENT",
            # 3) MONTHLY BYDAY=-1FR (last Friday of Nov=Nov 27, Dec=Dec 25, Jan=Jan 29)
            "BEGIN:VEVENT",
            "UID:series-monthly",
            "DTSTART;TZID=Asia/Shanghai:20261127T170000",
            "DURATION:PT60M",
            "SUMMARY:月末复盘",
            "RRULE:FREQ=MONTHLY;BYDAY=-1FR",
            "END:VEVENT",
            # 4) Standalone CANCELLED event must be ignored.
            "BEGIN:VEVENT",
            "UID:ev-cancelled",
            "DTSTART;TZID=Asia/Shanghai:20261213T180000",
            "DURATION:PT30M",
            "STATUS:CANCELLED",
            "SUMMARY:已取消会议",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    events = parse_ics_events(
        ics,
        dt.datetime(2026, 11, 1, 0, 0, tzinfo=tz),
        dt.datetime(2027, 1, 31, 23, 59, 59, tzinfo=tz),
        local_tz=tz,
    )
    titles = [e.title for e in events]
    assert "已取消会议" not in titles

    daily_hits = [(e.start.astimezone(tz).strftime("%Y-%m-%d %H:%M"), e.title) for e in events if "晨会" in e.title]
    assert sorted(daily_hits) == [
        ("2026-12-13 09:00", "晨会"),
        ("2026-12-17 11:00", "改期晨会"),
    ]

    weekly_dates = sorted(e.start.astimezone(tz).strftime("%Y-%m-%d") for e in events if e.title == "周例会")
    assert weekly_dates == ["2026-12-14", "2026-12-16", "2026-12-18"]

    monthly_dates = sorted(e.start.astimezone(tz).strftime("%Y-%m-%d") for e in events if e.title == "月末复盘")
    assert monthly_dates == ["2026-11-27", "2026-12-25", "2027-01-29"]


def test_calendar_system_reader_connected_and_empty_and_limits() -> None:
    tz = dt.datetime.fromtimestamp(1797148800.0).astimezone().tzinfo or dt.timezone.utc
    now_dt = dt.datetime(2026, 12, 13, 10, 0, 0, tzinfo=tz)
    wall = [now_dt.timestamp()]
    now = [50.0]

    # Build 15 upcoming events + 1 just-started (3 min ago, within 5 min grace) + 1 too old + 1 beyond 14d.
    sample_events: list[dict[str, Any]] = [
        {
            "start": now_dt - dt.timedelta(minutes=3),
            "minutes": 30,
            "title": "进行中的会议",
            "place": "A1",
        },
        {
            "start": now_dt - dt.timedelta(minutes=10),
            "minutes": 30,
            "title": "已过期会议",
        },
        {
            "start": now_dt + dt.timedelta(days=20),
            "minutes": 30,
            "title": "超期远期会议",
        },
    ]
    for i in range(15):
        sample_events.append(
            {
                "start": now_dt + dt.timedelta(hours=i + 1),
                "minutes": 45,
                "title": f"会议-{i:02d}-" + "长" * 100,
                "place": "室" * 80,
            }
        )

    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider = CalendarProvider(
        hub,
        system_reader=lambda _s, _e: {"status": "ok", "events": sample_events},
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider.refresh()
        env = hub.get("calendar")
        assert env["state"] == "ready"
        assert provider.status()["backend"] == "system"
        val = env["value"]
        assert val["source"] == "system"
        assert "2026-12-13" in val["days"]
        assert len(val["items"]) == 12
        assert val["items"][0]["title"] == "进行中的会议"
        assert all(item["title"] != "已过期会议" for item in val["items"])
        assert all(item["title"] != "超期远期会议" for item in val["items"])
        assert len(val["items"][1]["title"]) == 80
        assert len(val["items"][1]["place"]) == 60
        # Chronological order
        starts = [item["start"] for item in val["items"]]
        assert starts == sorted(starts)
    finally:
        provider.close()

    # Connected system calendar with 0 events still reports state="ready" with items=[].
    hub2 = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider2 = CalendarProvider(
        hub2,
        system_reader=lambda _s, _e: {"status": "ok", "events": []},
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider2.refresh()
        env2 = hub2.get("calendar")
        assert env2["state"] == "ready"
        assert provider2.status()["backend"] == "system"
        assert env2["value"] == {"source": "system", "days": [], "items": []}
    finally:
        provider2.close()


def test_calendar_permission_required_unavailable_and_auto_fallback_to_ics(tmp_path: Path) -> None:
    tz = dt.datetime.fromtimestamp(1797148800.0).astimezone().tzinfo or dt.timezone.utc
    now_dt = dt.datetime(2026, 12, 13, 10, 0, 0, tzinfo=tz)
    wall = [now_dt.timestamp()]
    now = [10.0]

    meeting_start = (now_dt + dt.timedelta(minutes=20)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    sample_ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:fb-1\r\n"
        f"DTSTART:{meeting_start}\r\n"
        "DURATION:PT45M\r\n"
        "SUMMARY:云端订阅会议\r\n"
        "LOCATION:线上\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )

    sys_mode = ["permission_required"]
    sys_calls = [0]

    def sys_reader(_s: dt.datetime, _e: dt.datetime) -> dict[str, Any]:
        sys_calls[0] += 1
        return {"status": sys_mode[0], "events": []}

    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider = CalendarProvider(
        hub,
        cache_root=tmp_path,
        fetcher=lambda _url: sample_ics.encode("utf-8"),
        system_reader=sys_reader,
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        # 1) Permission required and no ICS configured -> permission_required state.
        provider.refresh()
        assert hub.get("calendar")["state"] == "permission_required"
        assert hub.get("calendar")["value"] is None
        assert provider.status()["state"] == "permission_required"
        assert provider.status()["backend"] is None
        assert provider.status()["error"] == "需要系统日历权限"

        # 2) Adding ICS URL in "auto" mode seamlessly falls back to ICS!
        provider.configure({"enabled": True, "source": "auto", "ics_url": "https://cal.example.com/team.ics"})
        provider.refresh()
        env = hub.get("calendar")
        assert env["state"] == "ready"
        assert env["value"]["source"] == "ics"
        assert provider.status()["backend"] == "ics_url"
        assert env["value"]["items"][0]["title"] == "云端订阅会议"

        # 3) System unavailable and no ICS configured -> state="empty".
        sys_mode[0] = "unavailable"
        provider.configure({"enabled": True, "source": "auto", "ics_url": "", "ics_path": ""})
        provider.refresh()
        assert hub.get("calendar")["state"] == "empty"
        assert hub.get("calendar")["value"] is None
        assert provider.status()["backend"] is None

        # 4) Explicit source="ics" never calls system_reader.
        before = sys_calls[0]
        ics_file = tmp_path / "local.ics"
        ics_file.write_text(sample_ics, encoding="utf-8")
        provider.configure({"enabled": True, "source": "ics", "ics_path": str(ics_file)})
        provider.refresh()
        assert sys_calls[0] == before
        assert hub.get("calendar")["state"] == "ready"
        assert hub.get("calendar")["value"]["source"] == "ics"
        assert provider.status()["backend"] == "ics_path"

        # 5) Missing local file -> state="error" resets backend to None.
        provider.configure({"enabled": True, "source": "ics", "ics_path": str(tmp_path / "missing.ics")})
        provider.refresh()
        assert hub.get("calendar")["state"] == "error"
        assert provider.status()["state"] == "error"
        assert provider.status()["backend"] is None
    finally:
        provider.close()


def test_calendar_local_mtime_reload_url_stale_fallback_and_privacy(tmp_path: Path) -> None:
    tz = dt.datetime.fromtimestamp(1797148800.0).astimezone().tzinfo or dt.timezone.utc
    now_dt = dt.datetime(2026, 12, 13, 10, 0, 0, tzinfo=tz)
    wall = [now_dt.timestamp()]
    now = [100.0]

    start_utc = (now_dt + dt.timedelta(minutes=30)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def make_ics(title: str) -> str:
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:m1\r\n"
            f"DTSTART:{start_utc}\r\n"
            "DURATION:PT30M\r\n"
            f"SUMMARY:{title}\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

    secret_dir = tmp_path / "PRIVATE_FOLDER_XYZ"
    secret_dir.mkdir()
    ics_file = secret_dir / "personal_secret.ics"
    ics_file.write_text(make_ics("本地初版日程"), encoding="utf-8")

    # Local .ics mtime change detection (30s interval).
    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider = CalendarProvider(
        hub,
        cache_root=tmp_path / "cache",
        system_reader=lambda _s, _e: {"status": "unavailable", "events": []},
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider.configure({"enabled": True, "source": "ics", "ics_path": str(ics_file)})
        provider.poll_due()
        assert hub.get("calendar")["value"]["items"][0]["title"] == "本地初版日程"

        # Update file content and bump mtime explicitly so st_mtime_ns changes deterministically.
        ics_file.write_text(make_ics("本地更新后日程"), encoding="utf-8")
        st = ics_file.stat()
        os.utime(ics_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        now[0] += 30.0
        provider.poll_due()
        assert hub.get("calendar")["value"]["items"][0]["title"] == "本地更新后日程"

        # Privacy check: file path NEVER appears in published payload and no disk cache is written.
        serialized = json.dumps(hub.get("calendar"), ensure_ascii=False)
        assert "PRIVATE_FOLDER_XYZ" not in serialized
        assert "personal_secret.ics" not in serialized
        assert not (tmp_path / "cache").exists()
    finally:
        provider.close()

    # Remote URL stale fallback + privacy (secret token URL never leaked in payload or error).
    secret_url = "https://calendar.example.com/ical/SECRET_TOKEN_987654321/basic.ics"
    fail_url = [False]

    def fake_url_fetch(url: str) -> bytes:
        assert url == secret_url
        if fail_url[0]:
            raise RuntimeError(f"boom accessing {url}")
        return make_ics("远程订阅会议").encode("utf-8")

    hub2 = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0])
    provider2 = CalendarProvider(
        hub2,
        cache_root=tmp_path / "cache2",
        fetcher=fake_url_fetch,
        system_reader=lambda _s, _e: {"status": "unavailable", "events": []},
        now=lambda: now[0],
        wall=lambda: wall[0],
    )
    try:
        provider2.configure({"enabled": True, "source": "ics", "ics_url": secret_url})
        provider2.poll_due()
        assert hub2.get("calendar")["state"] == "ready"
        assert hub2.get("calendar")["value"]["items"][0]["title"] == "远程订阅会议"

        # After 10 minutes, remote URL temporarily fails -> stale fallback preserves events, never leaks URL!
        fail_url[0] = True
        now[0] += 600.0
        provider2.poll_due()
        env_stale = hub2.get("calendar")
        assert env_stale["state"] == "stale"
        assert env_stale["value"]["items"][0]["title"] == "远程订阅会议"
        serialized_stale = json.dumps(env_stale, ensure_ascii=False)
        assert "SECRET_TOKEN_987654321" not in serialized_stale
        assert "SECRET_TOKEN_987654321" not in (provider2.status()["error"] or "")
        assert not (tmp_path / "cache2").exists()
    finally:
        provider2.close()


def test_providers_integrate_cleanly_with_provider_manager(tmp_path: Path) -> None:
    hub = feeds_mod.FeedHub()
    mgr = capabilities.ProviderManager(hub, cache_root=tmp_path)
    weather = WeatherProvider(
        hub,
        cache_root=tmp_path,
        fetcher=lambda url: (
            {"results": [{"name": "香港", "latitude": 22.2783, "longitude": 114.1747}]}
            if "geocoding-api" in url
            else _sample_forecast()
        ),
    )
    cal = CalendarProvider(
        hub,
        cache_root=tmp_path,
        system_reader=lambda _s, _e: {"status": "ok", "events": []},
    )
    try:
        mgr.register(weather)
        mgr.register(cal)
        assert mgr.privacy_sensitive_topics() == {"calendar"}

        mgr.refresh("weather")
        mgr.refresh("calendar")
        assert hub.get("weather")["state"] == "ready"
        assert hub.get("calendar")["state"] == "ready"
        assert cal.status()["backend"] == "system"

        # Disabling clears topics to "disabled" and resets calendar backend to None.
        st_w = mgr.update_config("weather", {"enabled": False})
        st_c = mgr.update_config("calendar", {"enabled": False})
        assert st_w["state"] == "disabled" and hub.get("weather")["state"] == "disabled"
        assert st_c["state"] == "disabled" and st_c["backend"] is None and hub.get("calendar")["state"] == "disabled"
    finally:
        mgr.close()
