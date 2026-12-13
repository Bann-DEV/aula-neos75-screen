"""Tests for the generalized capability & feed platform core:

- FeedProvider & ProviderManager lifecycle, validation, demand routing, media/key-pulse forwarding
- FeedHub generalized publish_provider/clear_provider and 3 external channel families (agent, custom, status)
- Subscription parsing & FeedPolicy public vs sensitive authorization
- Settings persistence & Previewer privacy sanitization
- WidgetRunner demand/media callbacks & urgent cache filtering
- HTTP API (/api/capabilities, /api/widget/feeds/{custom,status}) and neos75ctl CLI
"""
from __future__ import annotations

import io
import json
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from neos75screen.live import capabilities as caps_mod, feeds as feeds_mod, library
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import cli as ctl
from neos75screen.service.client import ApiFailure, Client
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.preview import Previewer, sanitize_preview_data
from neos75screen.service.server import Service, _handler


class _MockWeatherProvider(caps_mod.FeedProvider):
    name = "weather"
    title = "逐时天气"
    description = "测试天气提供者"
    topic_prefix = "weather"
    opt_in = False
    privacy_sensitive = False

    def __init__(self, hub: feeds_mod.FeedHub, **kwargs: Any) -> None:
        super().__init__(hub, **kwargs)
        self.sync_calls: list[set[str]] = []
        self.refresh_count = 0
        self.closed = False

    def default_config(self) -> dict[str, Any]:
        return {"enabled": True, "city": "香港"}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        city = raw.get("city", cfg["city"])
        if not isinstance(city, str):
            raise ValueError("city 必须是字符串")
        cfg["city"] = city.strip()[:64]
        return cfg

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        super().sync_subscriptions(active_keys)
        self.sync_calls.append(set(active_keys))
        if self.enabled and active_keys:
            for key in sorted(active_keys):
                city = key.split(":", 1)[1] if ":" in key else self._config["city"]
                self.hub.publish_provider(key, {"city": city, "temp": 21.0})
            self._state = "ready"

    def refresh(self) -> None:
        self.refresh_count += 1
        if self.enabled:
            self.hub.publish_provider("weather", {"city": self._config["city"], "temp": 22.0 + self.refresh_count})
            self._state = "ready"

    def close(self) -> None:
        self.closed = True


class _MockLyricsProvider(caps_mod.FeedProvider):
    name = "lyrics"
    title = "同步歌词"
    description = "测试歌词提供者"
    topic_prefix = "lyrics"
    opt_in = False
    privacy_sensitive = False

    def __init__(self, hub: feeds_mod.FeedHub, **kwargs: Any) -> None:
        super().__init__(hub, **kwargs)
        self.tracks: list[dict[str, Any] | None] = []

    def on_media_track(self, track: dict[str, Any] | None) -> None:
        self.tracks.append(track)


class _MockTypingProvider(caps_mod.FeedProvider):
    name = "typing"
    title = "打字节奏统计"
    description = "测试打字统计提供者"
    topic_prefix = "typing"
    opt_in = True
    privacy_sensitive = True

    def __init__(self, hub: feeds_mod.FeedHub, **kwargs: Any) -> None:
        super().__init__(hub, **kwargs)
        self.pulses = 0

    def record_keypress(self) -> None:
        self.pulses += 1
        self.hub.publish_provider("typing", {"wpm": 60, "peak": 60, "count": self.pulses, "streak_s": 5})
        self._state = "ready"


class _MockCalendarProvider(caps_mod.FeedProvider):
    name = "calendar"
    title = "日程日历"
    description = "测试日历提供者"
    topic_prefix = "calendar"
    opt_in = False
    privacy_sensitive = True

    def default_config(self) -> dict[str, Any]:
        return {"enabled": True, "source": "auto", "ics_path": "", "ics_url": ""}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        for key in ("source", "ics_path", "ics_url"):
            val = raw.get(key, cfg[key])
            if not isinstance(val, str):
                raise ValueError(f"{key} 必须是字符串")
            cfg[key] = val.strip()
        if cfg["ics_url"] and not cfg["ics_url"].startswith(("http://", "https://")):
            raise ValueError("ics_url 必须以 http:// 或 https:// 开头")
        return cfg


# --- FeedProvider & ProviderManager --------------------------------------------------------------

def test_provider_manager_lifecycle_demand_disable_media_and_key_pulse() -> None:
    hub = feeds_mod.FeedHub()
    mgr = caps_mod.ProviderManager(hub)

    weather = mgr.register(_MockWeatherProvider(hub))
    lyrics = mgr.register(_MockLyricsProvider(hub))
    typing = mgr.register(_MockTypingProvider(hub))
    calendar = mgr.register(_MockCalendarProvider(hub))

    # Duplicate registration fails.
    with pytest.raises(ValueError):
        mgr.register(_MockWeatherProvider(hub))

    # Opt-in typing starts disabled with hub sentinel state="disabled".
    assert typing.status()["enabled"] is False
    assert typing.status()["state"] == "disabled"
    assert hub.get("typing")["state"] == "disabled"
    assert mgr.privacy_sensitive_topics() == {"typing", "calendar"}

    # Key pulses are ignored while typing is disabled.
    mgr.on_key_pulse()
    assert typing.pulses == 0

    # Demand routing delivers only matching topics to enabled providers.
    mgr.sync_demand({"weather", "weather:tokyo", "typing", "lyrics"})
    assert weather.sync_calls[-1] == {"weather", "weather:tokyo"}
    assert hub.get("weather")["value"] == {"city": "香港", "temp": 21.0}
    assert hub.get("weather:tokyo")["value"] == {"city": "tokyo", "temp": 21.0}
    assert typing.status()["active_keys"] == []  # still disabled!
    mgr.on_key_pulse()
    assert typing.pulses == 0

    # Enabling typing unlocks key pulse forwarding (only while subscribed!).
    st_on = mgr.update_config("typing", {"enabled": True})
    assert st_on["enabled"] is True and st_on["active_keys"] == ["typing"]
    assert hub.get("typing")["state"] == "empty"
    mgr.on_key_pulse()
    assert typing.pulses == 1
    assert hub.get("typing")["state"] == "ready"

    # Unsubscribing typing stops key pulses even though typing remains enabled.
    mgr.sync_demand({"weather"})
    mgr.on_key_pulse()
    assert typing.pulses == 1

    # Disabling weather clears both default and parameterized topics to "disabled".
    st_off = mgr.update_config("weather", {"enabled": False})
    assert st_off["enabled"] is False and st_off["state"] == "disabled" and st_off["active_keys"] == []
    assert hub.get("weather")["state"] == "disabled" and hub.get("weather")["value"] is None
    assert hub.get("weather:tokyo")["state"] == "disabled" and hub.get("weather:tokyo")["value"] is None

    # Partial update preserves city and re-enabling restores active subscription cleanly.
    mgr.update_config("weather", {"city": "上海"})
    assert mgr.configs()["weather"] == {"enabled": False, "city": "上海"}
    st_re = mgr.update_config("weather", {"enabled": True})
    assert st_re["enabled"] is True and st_re["config"]["city"] == "上海"
    assert hub.get("weather")["value"] == {"city": "上海", "temp": 21.0}

    # Validation rejects unknown keys and bad types; unknown provider raises KeyError.
    with pytest.raises(ValueError):
        mgr.update_config("weather", {"unknown_field": 1})
    with pytest.raises(ValueError):
        mgr.update_config("weather", {"enabled": "yes"})
    with pytest.raises(ValueError):
        mgr.update_config("calendar", {"ics_url": "ftp://invalid"})
    with pytest.raises(KeyError):
        mgr.update_config("nope", {"enabled": False})
    with pytest.raises(KeyError):
        mgr.refresh("nope")

    # Refresh triggers provider.refresh() when enabled.
    ref = mgr.refresh("weather")
    assert weather.refresh_count == 1
    assert ref["state"] == "ready"
    assert hub.get("weather")["value"]["temp"] == 23.0

    # Media track forwarding goes ONLY to enabled and actively subscribed providers.
    track = {"has_media": True, "title": "Song A", "artist": "Artist A", "album": "Alb", "app": "Spotify"}
    mgr.on_media_track(track)
    assert lyrics.tracks == []  # unsubscribed at line 177 -> never forwarded!
    mgr.sync_demand({"weather", "lyrics"})
    assert lyrics.tracks[-1] == track  # automatically replayed once re-subscribed
    mgr.update_config("lyrics", {"enabled": False})
    mgr.on_media_track({"has_media": True, "title": "Song B", "artist": "Artist B", "album": "", "app": "Spotify"})
    assert len(lyrics.tracks) == 1  # skipped while disabled

    # Resilient configure_all falls back cleanly on corrupt saved settings.
    mgr.configure_all({"weather": {"enabled": "bad-type", "city": "东京"}, "calendar": {"enabled": True}})
    assert mgr.configs()["weather"]["enabled"] is True
    assert calendar.status()["enabled"] is True

    mgr.close()
    assert weather.closed is True


# --- FeedHub provider topics, custom:<slug>, status* --------------------------------------------

def test_feed_hub_provider_topics_custom_and_status_channels() -> None:
    now = [100.0]
    wall = [1800000000.0]
    events: list[str] = []
    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0], on_change=events.append)

    # publish_provider supports parameterized keys, stale flag, permission_required, and error metadata.
    r1 = hub.publish_provider("weather:tokyo", {"city": "Tokyo", "temp": 18})
    assert r1 == 1
    assert hub.get("weather:tokyo")["state"] == "ready"
    # Identical value does not bump rev.
    assert hub.publish_provider("weather:tokyo", {"city": "Tokyo", "temp": 18}) == 1
    # Stale flag sets state="stale".
    r2 = hub.publish_provider("weather:tokyo", {"city": "Tokyo", "temp": 18}, stale=True, error="offline")
    assert r2 == 2
    env = hub.get("weather:tokyo")
    assert env["state"] == "stale" and env["error"] == "offline"
    # permission_required state works cleanly (for OS system calendar permission gate).
    hub.publish_provider("calendar", None, state="permission_required", error="需要日历权限")
    cal_env = hub.get("calendar")
    assert cal_env["state"] == "permission_required" and cal_env["value"] is None and cal_env["error"] == "需要日历权限"
    # clear_provider resets cleanly.
    hub.clear_provider("weather:tokyo", state="empty")
    assert hub.get("weather:tokyo")["state"] == "empty" and hub.get("weather:tokyo")["value"] is None
    # External prefixes cannot be written via publish_provider.
    with pytest.raises(ValueError):
        hub.publish_provider("custom:demo", {"a": 1})

    # custom:<slug> rejects bare `custom`, invalid slugs, empty objects, NaN, deep nesting, oversized payloads.
    for bad_ch in ("custom", "custom:", "custom:../x", "custom:BAD/SLUG"):
        with pytest.raises(feeds_mod.FeedBadRequest):
            hub.push_external(bad_ch, {"a": 1})
    for bad_body in ({}, {"ttl": 60}, {"v": float("nan")}, {"data": 1, "state": "bogus"}, {"data": 1, "ttl": 2}):
        with pytest.raises(feeds_mod.FeedBadRequest):
            hub.push_external("custom:demo", bad_body)
    deep: Any = 1
    for _ in range(8):
        deep = {"n": deep}
    with pytest.raises(feeds_mod.FeedBadRequest):
        hub.push_external("custom:demo", deep)
    with pytest.raises(feeds_mod.FeedPayloadTooLarge):
        hub.push_external("custom:demo", {"blob": "x" * (feeds_mod.MAX_FEED_BODY_BYTES + 100)})

    # Direct JSON object mode without TTL persists across time until cleared.
    m1 = hub.push_external("custom:btc", {"price": 95000, "change": "+2.4%"})
    assert m1["channel"] == "custom:btc" and m1["family"] == "custom" and m1["expires_at"] is None
    assert hub.get("custom:btc")["value"] == {"price": 95000, "change": "+2.4%"}
    now[0] += 99999.0
    wall[0] += 99999.0
    assert hub.expire_due() == []
    assert hub.get("custom:btc")["state"] == "ready"

    # Direct JSON object with TTL extracts ttl and expires cleanly on monotonic clock.
    m2 = hub.push_external("custom:sensor", {"temp": 24.5, "ttl": 30})
    assert m2["expires_at"] is not None
    assert hub.get("custom:sensor")["value"] == {"temp": 24.5}
    now[0] += 31.0
    wall[0] += 31.0
    assert hub.expire_due() == ["custom:sensor"]
    assert hub.get("custom:sensor")["state"] == "empty" and hub.get("custom:sensor")["value"] is None

    # Wrapper form supports arbitrary JSON-safe values (list/scalar/empty object) and state="stale".
    hub.push_external("custom:series", {"data": [1, 2, 3], "state": "stale", "ttl": 60})
    ser_env = hub.get("custom:series")
    assert ser_env["state"] == "stale" and ser_env["value"] == [1, 2, 3]
    with pytest.raises(feeds_mod.FeedBadRequest):
        hub.clear_external("custom:series", part="task")
    hub.clear_external("custom:series")
    assert hub.get("custom:series")["state"] == "empty"

    # status / status:<slug> validation, default 3600s TTL, and expiry.
    with pytest.raises(feeds_mod.FeedBadRequest):
        hub.push_external("status", {"mode": "invalid"})
    with pytest.raises(feeds_mod.FeedBadRequest):
        hub.push_external("status", {"mode": "focus", "extra": 1})
    sm = hub.push_external("status", {"mode": "Meeting", "sub": "  产品评审\n会议室  "})
    assert sm["channel"] == "status" and sm["family"] == "status" and sm["state"] == "ready"
    assert hub.get("status")["value"] == {"mode": "meeting", "sub": "产品评审 会议室"}
    assert hub.next_expiry() == pytest.approx(now[0] + feeds_mod.DEFAULT_STATUS_TTL_S)
    now[0] += feeds_mod.DEFAULT_STATUS_TTL_S + 1.0
    wall[0] += feeds_mod.DEFAULT_STATUS_TTL_S + 1.0
    assert hub.expire_due() == ["status"]
    assert hub.get("status")["state"] == "empty" and hub.get("status")["value"] is None

    # describe() exposes metadata only, never values, and distinguishes system / provider / external.
    desc = hub.describe()["topics"]
    assert desc["traffic"]["kind"] == "system"
    assert desc["calendar"]["kind"] == "provider"
    assert desc["custom:btc"]["kind"] == "external"
    assert "95000" not in json.dumps(desc, ensure_ascii=False)
    assert feeds_mod.MAX_EXTERNAL_CHANNELS == 32


# --- Subscription specs & FeedPolicy -------------------------------------------------------------

def test_subscription_specs_and_policy_public_vs_sensitive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)

    assert feeds_mod.parse_feed_specs("traffic keymap audio lyrics typing calendar weather status agent") == {
        "traffic": "traffic",
        "keymap": "keymap",
        "audio": "audio",
        "lyrics": "lyrics",
        "typing": "typing",
        "calendar": "calendar",
        "weather": "weather",
        "status": "status",
        "agent": "agent",
    }
    assert feeds_mod.parse_feed_specs("custom") == {}  # bare custom rejected

    # Weather parameterized specs
    assert feeds_mod.parse_feed_specs("weather:{city}", {"city": ""}) == {"weather": "weather"}
    assert feeds_mod.parse_feed_specs("weather:{city}", {"city": "  New   York  "}) == {"weather": "weather:new york"}
    assert feeds_mod.parse_feed_specs("weather:{city}", {"city": "香港"}) == {"weather": "weather:香港"}
    assert feeds_mod.parse_feed_specs("weather:{city}", {"city": "22.3,114.2"}) == {"weather": "weather:22.3,114.2"}
    assert feeds_mod.parse_feed_specs("weather:{city}", {"city": "bad\ncity"}) == {"weather": None}
    assert feeds_mod.parse_feed_specs("weather:Tokyo") == {"weather": "weather:tokyo"}

    # Custom parameterized & multiple literal channels
    assert feeds_mod.parse_feed_specs("custom:{ch}", {"ch": ""}) == {"custom": None}
    assert feeds_mod.parse_feed_specs("custom:{ch}", {"ch": "../bad"}) == {"custom": None}
    assert feeds_mod.parse_feed_specs("custom:{ch}", {"ch": "gpu_temp"}) == {"custom": "custom:gpu_temp"}
    assert feeds_mod.parse_feed_specs("custom:btc custom:eth") == {"custom:btc": "custom:btc", "custom:eth": "custom:eth"}
    assert feeds_mod.parse_feed_specs("custom:../bad") == {"custom": None}

    # Status parameterized & literal channels
    assert feeds_mod.parse_feed_specs("status:{ch}", {"ch": ""}) == {"status": "status"}
    assert feeds_mod.parse_feed_specs("status:{ch}", {"ch": "desk"}) == {"status": "status:desk"}
    assert feeds_mod.parse_feed_specs("status:{ch}", {"ch": "../bad"}) == {"status": None}

    # FeedPolicy: public topics open to custom pages; sensitive topics gated by grants.
    custom_file = custom_dir / "my_dash.html"
    custom_file.write_text("<body></body>", encoding="utf-8")
    w_custom = library.Widget(custom_file.resolve())
    w_builtin = library.Widget((library.ROOT / "design" / "neos" / "neos_clock.html").resolve())

    policy = feeds_mod.FeedPolicy()
    for pub in ("traffic", "weather", "weather:tokyo", "custom:btc", "status", "status:desk"):
        assert policy.is_authorized(w_custom, pub) is True
        assert policy.is_authorized(w_builtin, pub) is True
    for sens in ("keymap", "calendar", "audio", "lyrics", "typing", "agent", "agent:codex"):
        assert policy.is_authorized(w_custom, sens) is False
        assert policy.is_authorized(w_builtin, sens) is True

    policy.set_grants({"custom:my_dash": ["calendar", "audio"]})
    assert policy.is_authorized(w_custom, "calendar") is True
    assert policy.is_authorized(w_custom, "audio") is True
    assert policy.is_authorized(w_custom, "typing") is False


# --- Settings & Previewer privacy sanitization ---------------------------------------------------

def test_settings_capabilities_and_preview_privacy_sanitization(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    s = Settings().update({"capabilities": {"weather": {"enabled": True, "city": "深圳"}}})
    s.save(path)
    reloaded = Settings.load(path)
    assert reloaded.capabilities == {"weather": {"enabled": True, "city": "深圳"}}

    for bad in ("nope", ["weather"], {"weather": "bad"}, {"weather": ["a"]}):
        with pytest.raises(ValueError):
            Settings().update({"capabilities": bad})  # type: ignore[dict-item]

    # Previewer strips privacy-sensitive live feeds from both data and cache keys.
    dirty = {
        "kb_battery": 80,
        "feeds": {
            "calendar": {"v": 1, "rev": 1, "state": "ready", "value": {"items": [{"title": "SECRET_MEETING"}]}},
            "typing": {"v": 1, "rev": 2, "state": "ready", "value": {"wpm": 110}},
            "agent:codex": {"v": 1, "rev": 3, "state": "ready", "value": {"title": "SECRET_TASK"}},
            "weather": {"v": 1, "rev": 1, "state": "ready", "value": {"city": "香港", "temp": 21}},
        },
    }
    sanitized = sanitize_preview_data(dirty)
    assert sanitized is not None
    assert set(sanitized["feeds"]) == {"weather"}
    assert "SECRET_MEETING" not in json.dumps(sanitized, ensure_ascii=False)
    assert "SECRET_TASK" not in json.dumps(sanitized, ensure_ascii=False)

    # All-sensitive feeds dict removes `feeds` key altogether.
    only_private = {"kb_battery": None, "feeds": {"calendar": {"value": "SECRET"}, "typing": {"value": 1}}}
    assert sanitize_preview_data(only_private) == {"kb_battery": None}

    previewer = Previewer(tmp_path / "cache", log=lambda *_: None)
    widget = library.resolve(["neos_clock"])[0]
    k_clean = previewer._key(widget, "Page 7", {"kb_battery": None})
    k_priv = previewer._key(widget, "Page 7", only_private)
    assert k_clean == k_priv


# --- WidgetRunner demand & media callbacks -------------------------------------------------------

def test_runner_subscription_and_media_callbacks_and_urgent_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)

    cpage = custom_dir / "pub_and_priv.html"
    cpage.write_text("<body></body>", encoding="utf-8")
    w_custom = library.Widget(cpage.resolve())
    w_a = library.resolve(["neos_agent?channel=codex"])[0]
    w_b = library.resolve(["neos_agent?channel=claude"])[0]

    hub = feeds_mod.FeedHub()
    policy = feeds_mod.FeedPolicy()
    sub_events: list[set[str]] = []
    media_events: list[dict | None] = []

    runner = WidgetRunner(
        [w_a, w_custom],
        out_dir=tmp_path / "out",
        feeds=hub,
        feed_policy=policy,
        on_subscriptions_changed=sub_events.append,
        on_media_change=media_events.append,
        log=lambda *_: None,
    )
    runner._resolve_widget_feeds(w_a, "agent:{channel}")
    # Custom page requests public `weather:tokyo` + unauthorized `calendar`.
    runner._resolve_widget_feeds(w_custom, "weather:tokyo calendar")
    runner._notify_subscriptions_changed()
    assert sub_events == [{"agent:codex", "weather:tokyo"}]  # unauthorized `calendar` excluded!

    # In-place option update changes subscription from agent:codex -> agent:claude.
    class FakeTab:
        def evaluate(self, fn: str, arg=None):
            return False

    runner._live_options.add(w_a)
    tabs = {w_a: FakeTab(), w_custom: FakeTab()}
    runner._apply_inplace_option_updates([w_b, w_custom], tabs)
    assert sub_events[-1] == {"agent:claude", "weather:tokyo"}

    # Stop empties demand.
    runner._notify_subscriptions_changed(force_empty=True)
    assert sub_events[-1] == set()

    # Media track notifications deduplicate identical tracks and emit None when media stops.
    runner._notify_media_change({"has_media": True, "title": "T1", "artist": "A1", "album": "B1", "app": "App"})
    runner._notify_media_change({"has_media": True, "title": "T1", "artist": "A1", "album": "B1", "app": "App"})
    runner._notify_media_change({"has_media": True, "title": "T2", "artist": "A1", "album": "B1", "app": "App"})
    runner._notify_media_change({"has_media": False, "title": "", "artist": "", "album": "", "app": ""})
    assert [m["title"] if m else None for m in media_events] == ["T1", "T2", None]

    # High-frequency typing/traffic topics are excluded from urgent cache invalidation keys.
    w_builtin = library.resolve(["neos_clock"])[0]
    runner._resolve_widget_feeds(w_builtin, "traffic typing weather:tokyo")
    hub.publish_system("traffic", {"down": 1.0, "up": 0.5, "history": []})
    hub.publish_provider("typing", {"wpm": 80})
    hub.publish_provider("weather:tokyo", {"city": "tokyo", "temp": 20})
    key_before = runner._page_feed_key(w_builtin, urgent_only=True)
    hub.publish_system("traffic", {"down": 2.0, "up": 0.5, "history": []})
    hub.publish_provider("typing", {"wpm": 95})
    assert runner._page_feed_key(w_builtin, urgent_only=True) == key_before
    hub.publish_provider("weather:tokyo", {"city": "tokyo", "temp": 21})
    assert runner._page_feed_key(w_builtin, urgent_only=True) != key_before


# --- HTTP API & CLI end-to-end -------------------------------------------------------------------

def test_http_capabilities_and_cli_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    invalidated: list[str] = []
    fake_previewer = SimpleNamespace(
        dirs=[],
        invalidate=lambda: invalidated.append("preview"),
        set_sensitive_topics=lambda _t: None,
        close=lambda: None,
    )
    engine = Engine(
        Settings(run_on_start=False),
        fake=True,
        config=tmp_path / "pages.json",
        settings_path=tmp_path / "settings.json",
        previewer=fake_previewer,
        log_stdout=False,
    )
    # Stub live network fetchers if the real WeatherProvider is registered, so tests stay 100% offline.
    weather_prov = engine.capabilities.get("weather")
    if weather_prov is None:
        engine.capabilities.register(_MockWeatherProvider(engine.feeds))
    elif hasattr(weather_prov, "_fetcher"):
        def _fake_weather_fetch(url: str) -> bytes:
            if "geocoding-api.open-meteo.com" in url:
                return json.dumps({
                    "results": [{"name": "成都", "latitude": 30.67, "longitude": 104.06}]
                }).encode("utf-8")
            return json.dumps({
                "current": {"time": "2026-12-13T16:00", "temperature_2m": 16.0, "apparent_temperature": 15.0, "weather_code": 1},
                "hourly": {
                    "time": [f"2026-12-13T{h:02d}:00" for h in range(16, 22)],
                    "temperature_2m": [16.0, 15.5, 14.5, 13.5, 12.5, 12.0],
                },
                "daily": {"time": ["2026-12-13"], "temperature_2m_max": [18.0], "temperature_2m_min": [9.0]},
            }).encode("utf-8")

        monkeypatch.setattr(weather_prov, "_fetcher", _fake_weather_fetch)
    if engine.capabilities.get("typing") is None:
        engine.capabilities.register(_MockTypingProvider(engine.feeds))
    if engine.capabilities.get("calendar") is None:
        engine.capabilities.register(_MockCalendarProvider(engine.feeds))

    svc = Service(engine, port=0, discovery=tmp_path / "service.json", poll_interval=0.01)
    thread = svc.start_background()
    try:
        deadline = time.monotonic() + 5
        api = None
        while time.monotonic() < deadline:
            if (tmp_path / "service.json").exists():
                try:
                    api = Client.discover(tmp_path / "service.json", timeout=2)
                    break
                except Exception:
                    pass
            time.sleep(0.02)
        assert api is not None

        # Header-only auth enforced on /api/capabilities.
        def raw_dispatch(method: str, path: str, body: bytes = b"", token: str | None = None) -> tuple[int, dict]:
            cls = _handler(svc)
            h = cls.__new__(cls)
            h.path = path
            h.headers = {"Host": "localhost", "Content-Length": str(len(body))}
            if token is not None:
                h.headers["X-Neos75-Token"] = token
            h.rfile, h._json = io.BytesIO(body), Mock()
            h._dispatch(method)
            return h._json.call_args.args

        st_q, _ = raw_dispatch("GET", f"/api/capabilities?token={svc.token}")
        assert st_q == 401

        # GET /api/capabilities returns schema + external_families.
        caps_resp = api.get("/api/capabilities")
        assert caps_resp["v"] == 1
        assert caps_resp["external_families"] == ["agent", "custom", "status"]
        by_name = {c["name"]: c for c in caps_resp["capabilities"]}
        assert {"weather", "typing", "calendar"} <= set(by_name)
        assert by_name["typing"]["enabled"] is False
        assert by_name["typing"]["opt_in"] is True
        assert by_name["typing"]["privacy_sensitive"] is True
        assert by_name["typing"]["state"] == "disabled"
        assert by_name["calendar"]["privacy_sensitive"] is True

        # PUT /api/capabilities/{name} updates & persists to settings.json; 404/400 handled.
        updated = api.put("/api/capabilities/weather", {"city": "成都"})
        assert updated["config"]["city"] == "成都"
        saved_settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert saved_settings["capabilities"]["weather"]["city"] == "成都"
        assert invalidated  # preview cache invalidated

        with pytest.raises(ApiFailure) as err_404:
            api.put("/api/capabilities/does_not_exist", {"enabled": True})
        assert err_404.value.status == 404

        with pytest.raises(ApiFailure) as err_400:
            api.put("/api/capabilities/weather", {"enabled": "not-bool"})
        assert err_400.value.status == 400

        # POST /api/capabilities/{name}/refresh works and 404s on unknown.
        ref = api.post("/api/capabilities/weather/refresh")
        assert ref["name"] == "weather"
        with pytest.raises(ApiFailure) as ref_404:
            api.post("/api/capabilities/nope/refresh")
        assert ref_404.value.status == 404

        # CLI: `neos75ctl capability list / set / refresh` (json flag before, between, after, or text mode)
        assert ctl.main(["capability", "list"]) == 0
        assert "weather" in capsys.readouterr().out

        assert ctl.main(["--json", "capability", "list"]) == 0
        cli_caps = json.loads(capsys.readouterr().out)
        assert cli_caps["external_families"] == ["agent", "custom", "status"]

        assert ctl.main(["capability", "--json", "list"]) == 0
        assert json.loads(capsys.readouterr().out)["v"] == 1

        assert ctl.main(["capability", "set", "weather", "city=杭州", "--json"]) == 0
        cli_set = json.loads(capsys.readouterr().out)
        assert cli_set["config"]["city"] == "杭州"

        assert ctl.main(["capability", "refresh", "weather", "--json"]) == 0
        cli_ref = json.loads(capsys.readouterr().out)
        assert cli_ref["name"] == "weather"

        # CLI: `neos75ctl feed push custom:<slug> --json ...` (both with and without output --json)
        assert ctl.main(["feed", "push", "custom:btc", "--json", '{"price":98000}', "--ttl", "120"]) == 0
        text_out = capsys.readouterr().out
        assert "custom:btc" in text_out
        assert engine.feeds.get("custom:btc")["value"] == {"price": 98000}

        assert ctl.main(["--json", "feed", "push", "custom:btc", "--json", '{"price":99000}']) == 0
        json_out = json.loads(capsys.readouterr().out)
        assert json_out["channel"] == "custom:btc" and json_out["family"] == "custom"
        assert engine.feeds.get("custom:btc")["value"] == {"price": 99000}

        # CLI: `neos75ctl --json feed push custom:pipe --stdin`
        monkeypatch.setattr("sys.stdin", io.StringIO('{"ok": true, "count": 7}'))
        assert ctl.main(["--json", "feed", "push", "custom:pipe", "--stdin"]) == 0
        pipe_out = json.loads(capsys.readouterr().out)
        assert pipe_out["channel"] == "custom:pipe"
        assert engine.feeds.get("custom:pipe")["value"] == {"ok": True, "count": 7}

        # CLI: `neos75ctl feed push status --mode focus --sub "深度工作中" --ttl 1800 --json`
        assert ctl.main(["feed", "push", "status", "--mode", "focus", "--sub", "深度工作中", "--ttl", "1800", "--json"]) == 0
        status_out = json.loads(capsys.readouterr().out)
        assert status_out["channel"] == "status" and status_out["family"] == "status"
        assert engine.feeds.get("status")["value"] == {"mode": "focus", "sub": "深度工作中"}

        assert ctl.main(["--json", "feed", "clear", "status"]) == 0
        cleared = json.loads(capsys.readouterr().out)
        assert cleared["state"] == "empty"
    finally:
        svc.shutdown()
        thread.join(15)
