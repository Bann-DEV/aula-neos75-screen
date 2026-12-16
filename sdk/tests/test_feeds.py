"""Tests for the per-page widget feed protocol, traffic history, keymap summary, and agent push API."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from neos75screen import keycodes, knobmap
from neos75screen.live import cdp, feeds as feeds_mod, library
from neos75screen.live.providers import SystemProvider
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import catalog, cli as ctl
from neos75screen.service.client import ApiFailure, Client
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.server import Service, _handler


# --- FeedHub protocol, expiry, rate limits & validation ------------------------------------------

def test_feed_hub_external_channels_separate_ttl_idempotency_and_isolation() -> None:
    now = [100.0]
    wall = [1797150000.0]
    events: list[str] = []
    hub = feeds_mod.FeedHub(now=lambda: now[0], wall=lambda: wall[0], on_change=events.append)

    # Reserved system topics cannot be written or cleared via external endpoints.
    for reserved in ("traffic", "keymap", "system", "media", "audio", "weather", "calendar", "lyrics", "typing"):
        with pytest.raises(feeds_mod.FeedForbidden):
            hub.push_external(reserved, {"state": "running", "title": "bad"})
        with pytest.raises(feeds_mod.FeedForbidden):
            hub.clear_external(reserved)

    for bad_name in ("", "other", "agent:", "agent:../x", "agent:UPPER/BAD", "agent:" + "a" * 33):
        with pytest.raises(feeds_mod.FeedBadRequest):
            hub.push_external(bad_name, {"state": "running"})

    # Two channels stay strictly isolated.
    m1 = hub.push_external("agent:codex", {
        "source": "Codex", "project": "Néos", "state": "running", "title": "运行测试", "progress": 40, "ttl": 30,
        "windows": [{"label": "5 小时", "used": 62, "reset": "1 小时后重置"}], "quota_ttl": 300,
    })
    m2 = hub.push_external("agent:claude", {
        "source": "Claude", "project": "Docs", "state": "waiting", "title": "待确认", "ttl": 60,
    })
    assert m1["channel"] == "agent:codex" and m1["rev"] == 1 and m1["has_task"] and m1["has_quota"]
    assert m2["channel"] == "agent:claude" and m2["rev"] == 1 and m2["has_task"] and not m2["has_quota"]

    # Idempotent retry updates rev without clobbering the other channel or existing quota.
    hub.push_external("agent:codex", {"source": "Codex", "project": "Néos", "state": "running", "title": "运行测试", "progress": 60, "ttl": 30})
    env_codex = hub.get("agent:codex")
    assert env_codex["v"] == 1 and env_codex["rev"] == 2 and env_codex["state"] == "ready"
    assert env_codex["value"]["progress"] == 60
    assert len(env_codex["value"]["windows"]) == 1
    assert hub.get("agent:claude")["value"]["title"] == "待确认"

    # Task expires at t + 30 while quota stays alive until t + 300.
    now[0] += 35.0
    wall[0] += 35.0
    expired = hub.expire_due()
    assert expired == ["agent:codex"]
    env_after_task = hub.get("agent:codex")
    assert env_after_task["rev"] == 3 and env_after_task["state"] == "ready"
    assert env_after_task["value"]["state"] is None and env_after_task["value"]["title"] == ""
    assert env_after_task["value"]["windows"] == [{"label": "5 小时", "used": 62, "reset": "1 小时后重置"}]

    # Quota expires at t + 300 -> channel transitions cleanly to empty with bumped rev.
    now[0] += 300.0
    wall[0] += 300.0
    env_empty = hub.get("agent:codex")
    assert env_empty["rev"] == 4 and env_empty["state"] == "empty" and env_empty["value"] is None
    assert hub.get("agent:claude")["state"] == "empty"

    # Partial delete clears only task or only quota.
    hub.push_external("agent", {
        "source": "CI", "state": "done", "title": "构建完成", "ttl": 120,
        "windows": [{"label": "本周", "used": 25}], "quota_ttl": 600,
    })
    hub.clear_external("agent", part="task")
    env_q = hub.get("agent")
    assert env_q["state"] == "ready" and env_q["value"]["state"] is None and len(env_q["value"]["windows"]) == 1
    hub.clear_external("agent")
    env_cleared = hub.get("agent")
    assert env_cleared["state"] == "empty" and env_cleared["value"] is None and env_cleared["rev"] > env_q["rev"]


def test_feed_hub_validation_rate_limit_and_channel_cap() -> None:
    now = [10.0]
    hub = feeds_mod.FeedHub(now=lambda: now[0])

    # Validation errors
    for bad in (
        "not-a-dict",
        {},
        {"unknown": 1, "state": "running"},
        {"state": "bogus"},
        {"state": "running", "progress": True},
        {"state": "running", "progress": float("nan")},
        {"state": "running", "ttl": 1},
        {"state": "running", "ttl": 999999},
        {"windows": [{"label": "", "used": 10}]},
        {"windows": [{"label": "a", "used": 10}] * 5},
        {"state": "running", "replace": "yes"},
    ):
        with pytest.raises(feeds_mod.FeedBadRequest):
            hub.push_external("agent", bad)

    # Nesting depth guard
    deep: dict = {"a": 1}
    for _ in range(8):
        deep = {"n": deep}
    with pytest.raises(feeds_mod.FeedBadRequest):
        feeds_mod.validate_agent_payload({"state": "running", "windows": [deep]})

    # Rate limit triggers after burst, then recovers with monotonic time.
    for _ in range(int(feeds_mod.RATE_LIMIT_BURST)):
        hub.push_external("agent:burst", {"state": "running", "title": "step"})
    with pytest.raises(feeds_mod.FeedRateLimited):
        hub.push_external("agent:burst", {"state": "running", "title": "too fast"})
    now[0] += 1.0
    hub.push_external("agent:burst", {"state": "running", "title": "recovered"})

    # Channel cap: 16 active external channels max (agent:burst is already #1).
    for i in range(feeds_mod.MAX_EXTERNAL_CHANNELS - 1):
        hub.push_external(f"agent:ch{i}", {"state": "running", "title": f"job {i}"})
    with pytest.raises(feeds_mod.FeedLimitReached):
        hub.push_external("agent:overflow", {"state": "running", "title": "nope"})
    # Clearing one frees a slot; rev never resets to 0.
    cleared = hub.clear_external("agent:ch0")
    assert cleared["state"] == "empty" and cleared["rev"] == 2
    reused = hub.push_external("agent:overflow", {"state": "running", "title": "ok"})
    assert reused["rev"] == 1


# --- FeedPolicy canonical-path authorization -----------------------------------------------------

def test_feed_policy_uses_canonical_path_never_filename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)

    builtin_keymap = library.Widget((library.ROOT / "design" / "neos" / "neos_keymap.html").resolve())
    builtin_agent = library.Widget((library.ROOT / "design" / "neos" / "neos_agent.html").resolve(), "channel=codex")
    shadow_agent = custom_dir / "neos_agent.html"
    shadow_agent.write_text("<body data-feeds='agent keymap traffic'></body>", encoding="utf-8")
    shadow_widget = library.Widget(shadow_agent.resolve())

    policy = feeds_mod.FeedPolicy()
    assert policy.is_authorized(builtin_keymap, "keymap") is True
    assert policy.is_authorized(builtin_agent, "agent:codex") is True
    assert policy.is_authorized(shadow_widget, "traffic") is True
    assert policy.is_authorized(shadow_widget, "keymap") is False
    assert policy.is_authorized(shadow_widget, "agent") is False
    assert policy.is_authorized(shadow_widget, "agent:codex") is False

    # Explicit grant by custom stem unlocks only granted topics; revocation takes effect immediately.
    policy.set_grants({"custom:neos_agent": ["agent:*"]})
    assert policy.is_authorized(shadow_widget, "agent") is True
    assert policy.is_authorized(shadow_widget, "agent:codex") is True
    assert policy.is_authorized(shadow_widget, "keymap") is False

    policy.set_grants({})
    assert policy.is_authorized(shadow_widget, "agent") is False

    # Invalid ?channel option must never fall back to the default `agent` channel.
    assert feeds_mod.parse_feed_specs("agent:{channel}", {"channel": ""}) == {"agent": "agent"}
    assert feeds_mod.parse_feed_specs("agent:{channel}", {"channel": "Codex"}) == {"agent": "agent:codex"}
    assert feeds_mod.parse_feed_specs("agent:{channel}", {"channel": "../bad"}) == {"agent": None}


# --- Bidirectional network history, counter resets & sleep/wake guards ---------------------------

def test_system_provider_bidirectional_traffic_resets_and_sleep_guard() -> None:
    class DummySensors:
        def read(self) -> dict:
            return {}
        def close(self) -> None:
            pass

    provider = SystemProvider(interval=1.0, sensors=DummySensors())
    io_ = lambda r, s: SimpleNamespace(bytes_recv=r, bytes_sent=s)

    # First sample sets baseline only.
    assert provider._step_network(io_(10_000_000, 5_000_000), 100.0, 1000.0) == (0.0, 0.0, None)

    # Normal bidirectional sample: 4 MB/s down, 1.5 MB/s up.
    down, up, payload = provider._step_network(io_(14_000_000, 6_500_000), 101.0, 1001.0)
    assert (down, up) == (4.0, 1.5)
    assert payload is not None and payload["down"] == 4.0 and payload["up"] == 1.5
    assert payload["history"] == [[4.0, 1.5]]

    # Partial counter reset (download counter wrapped/reset) -> never negative!
    down, up, payload = provider._step_network(io_(500_000, 7_500_000), 102.0, 1002.0)
    assert down == 0.0 and up == 1.0
    assert payload is not None and payload["history"][-1] == [0.0, 1.0]

    # Full counter reset (both dropped) -> 0.0, 0.0, no spike.
    down, up, payload = provider._step_network(io_(100, 200), 103.0, 1003.0)
    assert (down, up) == (0.0, 0.0) and payload is not None

    # Sleep/wake where monotonic paused but wall clock jumped 300 s -> clears stale history, no spike!
    down, up, payload = provider._step_network(io_(900_000_000, 300_000_000), 104.0, 1304.0)
    assert (down, up) == (0.0, 0.0)
    assert payload is not None and payload["history"] == [] and payload["samples"] == 0

    # Long monotonic gap (> 10 s) also resets cleanly without a spike.
    provider._step_network(io_(902_000_000, 301_000_000), 105.0, 1305.0)
    assert len(provider.traffic_snapshot()["history"]) == 1
    down, up, payload = provider._step_network(io_(999_000_000, 399_000_000), 160.0, 1360.0)
    assert (down, up) == (0.0, 0.0) and payload["history"] == []

    # Ring buffer stays bounded to 60 samples.
    base_r, base_s, t, w = 1_000_000_000, 400_000_000, 200.0, 2000.0
    provider._step_network(io_(base_r, base_s), t, w)
    for i in range(1, 75):
        t += 1.0
        w += 1.0
        base_r += 1_000_000
        base_s += 500_000
        provider._step_network(io_(base_r, base_s), t, w)
    snap = provider.traffic_snapshot()
    assert snap is not None and len(snap["history"]) == 60 and snap["samples"] == 60

    # None counter handled safely.
    assert provider._step_network(None, 300.0, 2100.0) == (0.0, 0.0, None)


# --- Read-only keymap summary (no macro bodies, no executable paths, zero extra VIA polls) -------

def test_keymap_summary_excludes_secrets_and_updates_without_extra_via_polls(tmp_path: Path) -> None:
    cfg = knobmap.default_config()
    cfg["volume"]["press"] = {"action": "run", "target": "C:/Secret/my_private_tool.exe"}
    cfg["screen"]["press"] = {"action": "run", "target": "https://internal.corp/secret?token=xyz"}
    cfg["volume"]["hold_cw"] = {"action": "zoom_in"}
    cfg["volume"]["hold_ccw"] = {"action": "zoom_out"}
    cfg["screen"]["cw"] = {"action": "keys", "keys": "ctrl+shift+t"}

    summary = feeds_mod.build_keymap_summary(cfg, None)
    text = json.dumps(summary, ensure_ascii=False)
    assert "Secret" not in text and "my_private_tool" not in text and "token=xyz" not in text and "internal.corp" not in text
    assert summary["volumePress"] == "打开程序"
    assert summary["screenPress"] == "打开网址"
    assert summary["volumeHold"] == "缩放画面"
    assert summary["viaReady"] is False

    # Engine with --fake must NOT read VIA on startup; after kb.state() and writes it updates keymap without extra opens.
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
    try:
        opens = [0]
        real_opener = engine.kb._opener

        def counting_opener():
            opens[0] += 1
            return real_opener()

        engine.kb._opener = counting_opener
        initial = engine.feeds.get("keymap")
        assert initial["state"] == "ready" and initial["value"]["viaReady"] is False
        assert opens[0] == 0  # never polled VIA on startup!

        # One VIA state read populates macros/layers cleanly.
        engine.kb.state()
        assert opens[0] == 1
        after_read = engine.feeds.get("keymap")
        assert after_read["value"]["viaReady"] is True and after_read["rev"] > initial["rev"]

        # Writing a macro with sensitive text must NEVER leak the text into the feed.
        engine.kb.set_macros([[{"type": "text", "text": "SUPER_SECRET_PASSWORD_123"}]] + [[] for _ in range(15)])
        assert opens[0] == 2  # only the write itself, zero extra read!
        after_macro = engine.feeds.get("keymap")
        macro_json = json.dumps(after_macro, ensure_ascii=False)
        assert "SUPER_SECRET_PASSWORD_123" not in macro_json
        assert any(row[0] == "M1" and "1 步" in row[1] for row in after_macro["value"]["macros"])

        # Setting a display label updates the feed without opening HID at all.
        engine.kb.set_label("macros", 0, "一键编译")
        assert opens[0] == 2
        after_label = engine.feeds.get("keymap")
        assert any(row == ["M1", "一键编译"] for row in after_label["value"]["macros"])

        # Writing a key on layer 1 updates the cached layer summary without extra VIA polls.
        engine.kb.set_key(1, 0, 1, 0x00A8)  # Layer 1 F1 -> Mute
        assert opens[0] == 3
        after_key = engine.feeds.get("keymap")
        assert ["F1", "静音"] in after_key["value"]["layers"]["1"]

        # Changing PC-side knob config updates keymap immediately without touching VIA.
        new_knobs = knobmap.default_config()
        new_knobs["screen"]["press"] = {"action": "cycle_style"}
        engine.set_knob_settings(new_knobs)
        assert opens[0] == 3
        assert engine.feeds.get("keymap")["value"]["screenPress"] == "切换样式"
    finally:
        engine.close()


# --- WidgetRunner incremental per-tab delivery, compatibility & cache invalidation ---------------

def test_runner_feed_subscription_incremental_delivery_and_revocation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)

    custom_page = custom_dir / "my_agent.html"
    custom_page.write_text('<body data-feeds="agent:{channel} traffic"></body>', encoding="utf-8")

    w_clock = library.resolve(["neos_clock"])[0]
    w_agent_a = library.resolve(["neos_agent?channel=codex"])[0]
    w_agent_b = library.resolve(["neos_agent?channel=claude"])[0]
    w_custom = library.Widget(custom_page.resolve(), "channel=codex")

    hub = feeds_mod.FeedHub()
    policy = feeds_mod.FeedPolicy({"custom:my_agent": ["agent:*"]})
    hub.push_external("agent:codex", {"source": "Codex", "state": "running", "title": "Task A", "progress": 50})
    hub.push_external("agent:claude", {"source": "Claude", "state": "waiting", "title": "Task B"})
    hub.publish_system("traffic", {"down": 5.0, "up": 1.0, "history": [[5.0, 1.0]]})

    runner = WidgetRunner([w_clock, w_agent_a, w_agent_b, w_custom], out_dir=tmp_path / "out",
                          feeds=hub, feed_policy=policy, log=lambda *_: None)
    runner._resolve_widget_feeds(w_clock, "")
    runner._resolve_widget_feeds(w_agent_a, "agent:{channel}")
    runner._resolve_widget_feeds(w_agent_b, "agent:{channel}")
    runner._resolve_widget_feeds(w_custom, "agent:{channel} traffic")

    sent: list[tuple[object, dict]] = []
    monkeypatch.setattr("neos75screen.live.render.update_widget", lambda page, data: sent.append((page, dict(data))))

    t_clock, t_a, t_b, t_custom = object(), object(), object(), object()

    # 1. Unsubscribed existing page never receives `feeds`.
    runner._update_tab(t_clock, {"now": 1000, "cpu": 10}, widget=w_clock)
    assert "feeds" not in sent[-1][1]

    # 2. Built-in agent pages receive only their own channel on first frame, then omit unchanged feeds.
    runner._update_tab(t_a, {"now": 1000}, widget=w_agent_a)
    assert sent[-1][1]["feeds"]["agent"]["value"]["title"] == "Task A"
    runner._update_tab(t_a, {"now": 2000}, widget=w_agent_a)
    assert "feeds" not in sent[-1][1]  # steady-state deduplicated!

    runner._update_tab(t_b, {"now": 1000}, widget=w_agent_b)
    assert sent[-1][1]["feeds"]["agent"]["value"]["title"] == "Task B"

    # 3. Updating channel A sends delta only to tab A (not tab B).
    hub.push_external("agent:codex", {"source": "Codex", "state": "done", "title": "Done A", "progress": 100})
    runner._update_tab(t_a, {"now": 3000}, widget=w_agent_a)
    assert sent[-1][1]["feeds"]["agent"]["value"]["state"] == "done"
    runner._update_tab(t_b, {"now": 3000}, widget=w_agent_b)
    assert "feeds" not in sent[-1][1]

    # 4. Custom page with grant receives both topics, then only traffic when traffic changes.
    runner._update_tab(t_custom, {"now": 3000}, widget=w_custom)
    assert set(sent[-1][1]["feeds"]) == {"agent", "traffic"}
    hub.publish_system("traffic", {"down": 8.0, "up": 2.0, "history": [[5.0, 1.0], [8.0, 2.0]]})
    runner._update_tab(t_custom, {"now": 4000}, widget=w_custom)
    assert set(sent[-1][1]["feeds"]) == {"traffic"}

    # 5. Revoking grant immediately delivers `unauthorized` (with feeds_reset) instead of old task.
    policy.set_grants({})
    runner._resolve_widget_feeds(w_custom, "agent:{channel} traffic")
    runner._tab_feed_revs.pop(t_custom, None)
    runner._tab_feeds_reset.add(t_custom)
    runner._update_tab(t_custom, {"now": 5000}, widget=w_custom)
    assert sent[-1][1]["feeds_reset"] is True
    assert sent[-1][1]["feeds"]["agent"]["state"] == "unauthorized"
    assert sent[-1][1]["feeds"]["agent"]["value"] is None
    assert sent[-1][1]["feeds"]["traffic"]["state"] == "ready"

    # 6. Clearing channel A sends explicit empty envelope.
    hub.clear_external("agent:codex")
    runner._update_tab(t_a, {"now": 6000}, widget=w_agent_a)
    assert sent[-1][1]["feeds"]["agent"]["state"] == "empty"
    assert sent[-1][1]["feeds"]["agent"]["value"] is None


def test_runner_cache_invalidates_only_subscribed_pages_on_agent_change(tmp_path: Path) -> None:
    w_clock = library.resolve(["neos_clock"])[0]
    w_net = library.resolve(["neos_network"])[0]
    w_agent = library.resolve(["neos_agent"])[0]
    hub = feeds_mod.FeedHub()
    runner = WidgetRunner([w_clock, w_net, w_agent], out_dir=tmp_path / "out", feeds=hub, log=lambda *_: None)
    runner._resolve_widget_feeds(w_clock, "")
    runner._resolve_widget_feeds(w_net, "traffic")
    runner._resolve_widget_feeds(w_agent, "agent:{channel}")
    runner._warm = False

    base = {"has_media": False, "title": "", "artist": "", "album": "", "app": "", "source": "", "artwork_id": ""}
    runner._changed_previews(base, {}, 10.0)
    runner._cache_due.clear()

    # 1 Hz traffic tick must NOT mark neos_network as urgent cache invalidation.
    hub.publish_system("traffic", {"down": 1.0, "up": 0.5, "history": [[1.0, 0.5]]})
    runner._changed_previews(base, {}, 11.0)
    assert runner._cache_due == {}

    # Pushing or clearing agent feed invalidates ONLY the agent page slot (index 2).
    runner._exit_frames[2] = b"old-jpeg"
    hub.push_external("agent", {"source": "Codex", "state": "running", "title": "Build"})
    runner._changed_previews(base, {}, 12.0)
    assert set(runner._cache_due) == {2}
    assert 2 not in runner._exit_frames


def test_inplace_channel_switch_and_settings_grant_revocation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    w_a = library.resolve(["neos_agent?channel=codex"])[0]
    w_b = library.resolve(["neos_agent?channel=claude"])[0]
    hub = feeds_mod.FeedHub()
    hub.push_external("agent:codex", {"source": "Codex", "state": "running", "title": "From Codex"})
    hub.push_external("agent:claude", {"source": "Claude", "state": "waiting", "title": "From Claude"})
    runner = WidgetRunner([w_a], out_dir=tmp_path / "out", feeds=hub, log=lambda *_: None)
    runner._resolve_widget_feeds(w_a, "agent:{channel}")
    runner._live_options.add(w_a)

    sent: list[dict] = []
    monkeypatch.setattr("neos75screen.live.render.update_widget", lambda page, data: sent.append(dict(data)))

    class FakeTab:
        def __init__(self) -> None:
            self.opts_calls: list[object] = []

        def evaluate(self, fn: str, arg=None):
            self.opts_calls.append(arg)
            return False

    tab = FakeTab()
    runner._update_tab(tab, {"now": 1000}, widget=w_a)
    assert sent[-1]["feeds"]["agent"]["value"]["title"] == "From Codex"

    # Switching ?channel=codex -> ?channel=claude in-place resets tab feed revs and delivers Claude immediately.
    tabs = {w_a: tab}
    assert runner._can_update_options_inplace([w_a], [w_b], tabs, {})
    runner._apply_inplace_option_updates([w_b], tabs)
    runner._update_tab(tab, {"now": 2000}, widget=w_b)
    assert sent[-1]["feeds_reset"] is True
    assert sent[-1]["feeds"]["agent"]["value"]["title"] == "From Claude"

    # Engine.update_settings changing feed_grants updates policy, invalidates runner & previewer without restarting.
    invalidated = []
    fake_previewer = SimpleNamespace(dirs=[], invalidate=lambda: invalidated.append("preview"), close=lambda: None)
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json",
                    settings_path=tmp_path / "settings.json", previewer=fake_previewer, log_stdout=False)
    try:
        engine._runner = runner  # type: ignore[assignment]
        engine.push_feed("agent", {"source": "Codex", "state": "running", "title": "SECRET_LIVE_TASK"})
        # Preview data never includes live feeds (prevents leaking task titles to disk thumbnails).
        assert "feeds" not in engine.preview_data()
        assert "SECRET_LIVE_TASK" not in json.dumps(engine.preview_data(), ensure_ascii=False)

        updated = engine.update_settings({"feed_grants": {"custom:my_page": ["agent:*"]}})
        assert updated["feed_grants"] == {"custom:my_page": ["agent:*"]}
        assert runner._feeds_dirty.is_set()
        assert invalidated == ["preview"]
    finally:
        engine._runner = None
        engine.close()


# --- HTTP API auth, size limits, privacy & CLI ---------------------------------------------------

def test_http_feeds_auth_size_limit_privacy_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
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

        # Query-string ?token= must be rejected on /api/widget/feeds (header required).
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

        status, _ = raw_dispatch("GET", f"/api/widget/feeds?token={svc.token}")
        assert status == 401
        status, _ = raw_dispatch("PUT", f"/api/widget/feeds/agent?token={svc.token}", b'{"state":"running"}')
        assert status == 401

        # Oversized body (>16 KiB) rejected with 413 before JSON parsing.
        big = b'{"state":"running","title":"' + (b"x" * (feeds_mod.MAX_FEED_BODY_BYTES + 10)) + b'"}'
        status, _ = raw_dispatch("PUT", "/api/widget/feeds/agent", big, token=svc.token)
        assert status == 413

        # Reserved system topic rejected with 403.
        with pytest.raises(ApiFailure) as err:
            api.put("/api/widget/feeds/traffic", {"state": "running"})
        assert err.value.status == 403

        # Subscribe to EventBus to verify SSE `feed` events never leak task titles.
        sub = engine.bus.subscribe()
        try:
            pushed = api.put("/api/widget/feeds/agent", {
                "source": "Codex", "project": "Néos", "state": "waiting",
                "title": "PRIVATE_TASK_TITLE_DO_NOT_LEAK", "progress": 75,
                "windows": [{"label": "5 小时", "used": 40}],
            })
            assert pushed["channel"] == "agent" and pushed["state"] == "ready" and pushed["rev"] == 1
            feed_events = []
            while not sub.empty():
                ev = sub.get_nowait()
                if ev.get("type") == "feed":
                    feed_events.append(ev)
            assert feed_events and feed_events[-1]["channel"] == "agent"
            assert "PRIVATE_TASK_TITLE_DO_NOT_LEAK" not in json.dumps(feed_events, ensure_ascii=False)
        finally:
            engine.bus.unsubscribe(sub)

        # GET /api/widget/feeds returns metadata only (no private task title).
        listing = api.get("/api/widget/feeds")
        assert "agent" in listing["topics"] and "keymap" in listing["topics"] and "traffic" in listing["topics"]
        assert "PRIVATE_TASK_TITLE_DO_NOT_LEAK" not in json.dumps(listing, ensure_ascii=False)

        # CLI `neos75ctl feed push / list / clear` works end-to-end.
        rc = ctl.main(["--json", "feed", "push", "agent:codex", "--source", "Codex", "--project", "Néos",
                       "--state", "running", "--title", "执行测试", "--progress", "55",
                       "--window", "5 小时:60:2 小时后重置"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["channel"] == "agent:codex" and out["state"] == "ready"
        assert engine.feeds.get("agent:codex")["value"]["windows"] == [{"label": "5 小时", "used": 60, "reset": "2 小时后重置"}]

        rc = ctl.main(["--json", "feed", "list"])
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert "agent:codex" in listed["topics"]

        rc = ctl.main(["--json", "feed", "clear", "agent:codex", "--part", "task"])
        assert rc == 0
        part_cleared = json.loads(capsys.readouterr().out)
        assert part_cleared["has_task"] is False and part_cleared["has_quota"] is True

        rc = ctl.main(["--json", "feed", "clear", "agent:codex"])
        assert rc == 0
        all_cleared = json.loads(capsys.readouterr().out)
        assert all_cleared["state"] == "empty"

        # The skill can forward a real status-line shape without sending unrelated private fields.
        script = library.ROOT / ".claude/skills/neos75-screen/scripts/agent_usage.py"
        status = {"session_id": "PRIVATE", "rate_limits": {
            "five_hour": {"used_percentage": 0}, "seven_day": {"used_percentage": 31.5},
        }}
        proc = subprocess.run([sys.executable, "-B", script, "claude", "--channel", "agent"],
                              input=json.dumps(status).encode(), capture_output=True, check=True, timeout=15)
        meta = json.loads(proc.stdout)
        assert meta["channel"] == "agent" and meta["has_quota"] and meta["has_task"]
        value = engine.feeds.get("agent")["value"]
        assert value["windows"] == [{"label": "5 小时", "used": 0, "reset": ""},
                                    {"label": "7 天", "used": 31.5, "reset": ""}]
        assert "PRIVATE" not in (proc.stdout + proc.stderr).decode()
        assert value["title"] == "PRIVATE_TASK_TITLE_DO_NOT_LEAK"
    finally:
        svc.shutdown()
        thread.join(15)


# --- Browser tests: data.js feed merge, compatibility, and the 3 new pages -----------------------

@pytest.mark.browser
def test_data_js_feed_merge_and_new_pages_offline() -> None:
    def open_page(chrome, entry: str):
        widget = library.resolve([entry])[0]
        tab = chrome.new_page(width=480, height=360, scale=1)
        tab.goto(widget.url, timeout=10)
        return tab

    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        # 1. data.js incremental merge preserves other topics, handles null deletion & feeds_reset.
        with contextlib.closing(open_page(chrome, "neos_network")) as tab:
            cdp.update_widget(tab, {"feeds": {
                "traffic": {"v": 1, "rev": 1, "state": "ready", "value": {"down": 12.5, "up": 3.4, "history": [[12.5, 3.4]]}},
                "keymap": {"v": 1, "rev": 1, "state": "ready", "value": {"volumeTurn": "调节音量"}},
            }})
            cdp.update_widget(tab, {"feeds": {
                "traffic": {"v": 1, "rev": 2, "state": "ready", "value": {"down": 20.0, "up": 4.0, "history": [[12.5, 3.4], [20.0, 4.0]]}},
            }})
            assert tab.evaluate("() => [DATA.feeds.traffic.rev, DATA.feeds.keymap.rev, widgetFeed('traffic').down]") == [2, 1, 20.0]
            cdp.update_widget(tab, {"feeds": {"keymap": None}})
            assert tab.evaluate("() => ['keymap' in DATA.feeds, DATA.feeds.traffic.rev]") == [False, 2]
            # Verify live network page renders real numbers, switches styles/units, and handles empty live history.
            assert tab.evaluate("() => [downVal.textContent, upVal.textContent, waiting.hidden]") == ["20.0", "4.0", True]
            tab.evaluate("o => neos75SetOptions(o)", {"style": "split", "unit": "Mbps"})
            assert tab.evaluate("() => [document.body.classList.contains('split'), downVal.textContent, downUnit.textContent]") == [True, "160", "Mbps"]
            cdp.update_widget(tab, {"net": 0, "net_up": 0, "feeds": {
                "traffic": {"v": 1, "rev": 3, "state": "ready", "value": {"down": 0, "up": 0, "history": []}},
            }})
            assert tab.evaluate("() => [waiting.hidden, downLine.getAttribute('d')]") == [False, ""]

        # 2. neos_keymap: knobs, hold row, viaReady=false empty hint, layer select, knob cycling, XSS safety.
        with contextlib.closing(open_page(chrome, "neos_keymap")) as tab:
            cdp.update_widget(tab, {
                "frame": {"active": True, "dt_ms": 0, "inputs": []},
                "feeds": {"keymap": {"v": 1, "rev": 1, "state": "ready", "value": {
                    "enabled": True, "viaReady": False,
                    "volumeTurn": "调节音量", "volumePress": "<b>静音</b>", "volumeHold": "缩放画面",
                    "screenTurn": "切换页面", "screenPress": "切换样式", "screenHold": "",
                    "macros": [], "layers": {}, "layerIndex": None, "layer": [],
                }}},
            })
            assert tab.evaluate("() => [volumePress.textContent, volumeHold.hidden, screenHold.hidden]") == ["<b>静音</b>", False, True]
            # Knob input cycles to macros -> shows sync hint when viaReady is False.
            cdp.update_widget(tab, {"frame": {"active": True, "dt_ms": 50, "inputs": [{"knob": "screen", "gesture": "press"}]}})
            assert tab.evaluate("() => [empty.hidden, empty.textContent]") == [False, "打开「键盘」页同步键位"]
            # Once VIA summary arrives, layer tab displays exact layer number and bindings.
            cdp.update_widget(tab, {
                "frame": {"active": True, "dt_ms": 50, "inputs": [{"knob": "screen", "gesture": "cw"}]},
                "feeds": {"keymap": {"v": 1, "rev": 2, "state": "ready", "value": {
                    "enabled": True, "viaReady": True,
                    "volumeTurn": "调节音量", "volumePress": "静音", "volumeHold": "",
                    "screenTurn": "切换页面", "screenPress": "切换样式", "screenHold": "",
                    "macros": [["M1", "区域截图"]],
                    "layers": {"0": [["M1", "区域截图"]], "1": [["F1", "静音"], ["F2", "音量 −"]]},
                    "layerIndex": 1, "layer": [["F1", "静音"], ["F2", "音量 −"]],
                }}},
            })
            assert tab.evaluate("() => [panel.textContent, list.children.length, list.children[0].firstChild.textContent]") == ["查看层 1", 2, "F1"]

        # 3. neos_agent: live task, expiry auto-falls back to quota, full clear shows empty, XSS safe.
        with contextlib.closing(open_page(chrome, "neos_agent")) as tab:
            cdp.update_widget(tab, {
                "frame": {"active": True, "dt_ms": 0, "inputs": []},
                "feeds": {"agent": {"v": 1, "rev": 1, "state": "ready", "value": {
                    "source": "Codex", "project": "Néos", "state": "waiting",
                    "title": "<img src=x onerror=1>", "progress": 68,
                    "windows": [{"label": "5 小时", "used": 62, "reset": "1 小时后"}],
                }}},
            })
            assert tab.evaluate("() => [label.textContent, detail.textContent, progress.textContent, document.body.classList.contains('full')]") == [
                "等待确认", "<img src=x onerror=1>", "68%", False
            ]
            # Task expired while quota remains -> automatically displays full quota view.
            cdp.update_widget(tab, {
                "frame": {"active": True, "dt_ms": 50, "inputs": []},
                "feeds": {"agent": {"v": 1, "rev": 2, "state": "ready", "value": {
                    "source": "Codex", "project": "Néos", "state": None, "title": "", "progress": None,
                    "windows": [{"label": "5 小时", "used": 62, "reset": "1 小时后"}],
                }}},
            })
            assert tab.evaluate("() => [document.body.classList.contains('full'), empty.hidden]") == [True, True]
            # Full expiry / clear -> calm empty state.
            cdp.update_widget(tab, {
                "frame": {"active": True, "dt_ms": 50, "inputs": []},
                "feeds": {"agent": {"v": 1, "rev": 3, "state": "empty", "value": None}},
            })
            assert tab.evaluate("() => [empty.hidden, empty.textContent]") == [False, "等待任务更新"]

        with contextlib.closing(open_page(chrome, "neos_agent?view=quota")) as tab:
            assert "示例" in tab.evaluate("() => source.textContent")
            cdp.update_widget(tab, {"feeds": {"agent": {"state": "empty"}}})
            assert tab.evaluate("() => empty.textContent") == "等待用量更新"
            windows = [{"label": f"周期 {i}", "used": pct, "reset": "12/20 23:59 重置"}
                       for i, pct in enumerate([0, 32.4, 90, 100])]
            cdp.update_widget(tab, {"feeds": {"agent": {"state": "ready", "value": {
                "source": "Studio", "state": "running", "title": "不应显示任务", "windows": windows,
            }}}})
            assert tab.evaluate("() => source.textContent") == "Studio"
            assert tab.evaluate("() => [...quota.querySelectorAll('.row:not([hidden]) b')].map(e=>e.textContent)") == [
                "0%", "32.4%", "90%", "100%",
            ]
            assert tab.evaluate("""() => task.offsetHeight === 0 && [...quota.children].every(el => {
                const r = el.getBoundingClientRect();
                return r.top > 48 && r.bottom <= 360 && r.right <= 480;
            })""")
            # Unauthorized state.
            cdp.update_widget(tab, {
                "frame": {"active": True, "dt_ms": 50, "inputs": []},
                "feeds": {"agent": {"v": 1, "rev": 0, "state": "unauthorized", "value": None}},
            })
            assert tab.evaluate("() => empty.textContent") == "未授权读取此频道"

        # 4. Catalog exposes declared feeds on the 3 new pages without breaking existing ones.
        widgets_by_name = {w["name"]: w for w in catalog.widgets()}
        assert widgets_by_name["neos_keymap"]["feeds"] == ["keymap"]
        assert widgets_by_name["neos_network"]["feeds"] == ["traffic"]
        assert widgets_by_name["neos_agent"]["feeds"] == ["agent:{channel}"]
        assert "feeds" not in widgets_by_name["neos_clock"]
