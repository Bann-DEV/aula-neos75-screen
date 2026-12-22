"""Comprehensive tests for the generalized Stateful Background Runtime:

- FeedProvider.invoke() + ProviderManager background wake scheduler (`neos75-cap-sched`)
- Feed subscriptions & FeedPolicy openness for `timer` and `state:<ns>`
- StateStoreProvider (`state:<ns>`): persistence, generic actions, `daily_reset`, background `countdown`, limits
- TimerProvider (`timer`): default `ready`, actions, restart resume/expiry, background wake, `link_status`
- catalog.py `<meta name="neos75:actions">` & `data-control` parsing
- WidgetRunner `push_action()` & `on_foreground_change`
- ActionRouter -> Engine -> HTTP server -> `neos75ctl` CLI end-to-end
"""
from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from neos75screen.live import (
    actions as actions_mod,
    capabilities as caps_mod,
    feeds as feeds_mod,
    library,
    state_provider,
    timer_provider,
)
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import catalog, cli as ctl
from neos75screen.service.client import ApiFailure, Client
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.server import Service, _handler


# --- ProviderManager invoke() & background scheduler ---------------------------------------------

class _ScheduledProvider(caps_mod.FeedProvider):
    name = "sched_demo"
    title = "定时测试"
    description = "测试后台调度唤醒"
    topic_prefix = "sched_demo"

    def __init__(self, hub: feeds_mod.FeedHub, **kwargs: Any) -> None:
        super().__init__(hub, **kwargs)
        self.wake_at: float | None = None
        self.wakes: list[float] = []
        self.woke_event = threading.Event()
        self.fail_once = False

    def invoke(self, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        if action == "arm":
            delay = float(p.get("delay_s", 0.05))
            with self._lock:
                self.wake_at = time.monotonic() + delay
                self.woke_event.clear()
            return {"armed": True, "delay_s": delay}
        if action == "ping":
            return {"pong": p.get("value", 1)}
        return super().invoke(action, params)

    def next_wake_at(self) -> float | None:
        with self._lock:
            return self.wake_at

    def on_wake(self) -> None:
        with self._lock:
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("transient wake failure")
            self.wake_at = None
            self.wakes.append(time.monotonic())
        self.hub.publish_provider(self.topic_prefix, {"wakes": len(self.wakes)})
        self.woke_event.set()


def test_provider_manager_invoke_and_background_scheduler() -> None:
    hub = feeds_mod.FeedHub()
    mgr = caps_mod.ProviderManager(hub)
    try:
        prov = mgr.register(_ScheduledProvider(hub))
        base_prov = mgr.register(type("_Plain", (caps_mod.FeedProvider,), {"name": "plain", "title": "P"})(hub))

        # Default FeedProvider.invoke raises ValueError.
        with pytest.raises(ValueError, match="不支持动作"):
            base_prov.invoke("anything")
        with pytest.raises(KeyError):
            mgr.invoke("missing", "ping")
        with pytest.raises(ValueError):
            mgr.invoke("sched_demo", "")
        with pytest.raises(ValueError):
            mgr.invoke("sched_demo", "ping", "not-a-dict")  # type: ignore[arg-type]

        # Normal invoke returns result + updated capability status.
        res = mgr.invoke("sched_demo", "ping", {"value": 42})
        assert res["ok"] is True
        assert res["name"] == "sched_demo"
        assert res["action"] == "ping"
        assert res["result"] == {"pong": 42}
        assert res["capability"]["name"] == "sched_demo"

        # Background scheduler wakes precisely at `next_wake_at()` without polling.
        mgr.invoke("sched_demo", "arm", {"delay_s": 0.06})
        assert prov.woke_event.wait(timeout=2.0), "scheduler did not wake provider"
        assert len(prov.wakes) == 1
        assert hub.get("sched_demo")["value"] == {"wakes": 1}
        assert prov.next_wake_at() is None

        # Disabled provider rejects invoke and does not fire scheduled wakes.
        mgr.update_config("sched_demo", {"enabled": False})
        with pytest.raises(ValueError, match="未启用"):
            mgr.invoke("sched_demo", "ping")

        # Re-enabling and handling a transient exception in on_wake recovers cleanly.
        mgr.update_config("sched_demo", {"enabled": True})
        prov.fail_once = True
        mgr.invoke("sched_demo", "arm", {"delay_s": 0.02})
        assert prov.woke_event.wait(timeout=2.0), "scheduler did not recover after transient error"
        assert len(prov.wakes) == 2
    finally:
        mgr.close()


# --- feeds.py specs, policy & reserved topics ----------------------------------------------------

def test_feeds_timer_state_subscriptions_policy_and_reserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)

    assert feeds_mod.parse_feed_specs("timer state:water state:counter") == {
        "timer": "timer",
        "state:water": "state:water",
        "state:counter": "state:counter",
    }
    # Bare `state` rejected; invalid slugs never fall back.
    assert feeds_mod.parse_feed_specs("state") == {}
    assert feeds_mod.parse_feed_specs("state:../bad") == {"state": None}
    assert feeds_mod.parse_feed_specs("state:{ns}", {"ns": "water"}) == {"state": "state:water"}
    assert feeds_mod.parse_feed_specs("state:{ns}", {"ns": "state:water"}) == {"state": "state:water"}
    assert feeds_mod.parse_feed_specs("state:{ns}", {"ns": ""}) == {"state": None}
    assert feeds_mod.parse_feed_specs("state:{ns}", {"ns": "../bad"}) == {"state": None}

    # Custom pages get immediate public access to `timer` and `state:*` without feed_grants.
    custom_page = custom_dir / "my_counter.html"
    custom_page.write_text("<body data-feeds='timer state:water'></body>", encoding="utf-8")
    w_custom = library.Widget(custom_page.resolve())
    policy = feeds_mod.FeedPolicy()
    assert policy.is_authorized(w_custom, "timer") is True
    assert policy.is_authorized(w_custom, "state:water") is True
    assert policy.is_authorized(w_custom, "state") is False

    # Reserved topics cannot be written via external push API.
    hub = feeds_mod.FeedHub()
    for reserved in ("timer", "state", "state:water", "input"):
        with pytest.raises(feeds_mod.FeedForbidden):
            hub.push_external(reserved, {"data": {"x": 1}})


# --- StateStoreProvider --------------------------------------------------------------------------

def test_live_patches_are_immediate_in_memory_and_batched_on_disk(tmp_path: Path) -> None:
    now = [10.]
    hub = feeds_mod.FeedHub()
    store = state_provider.StateStoreProvider(hub, cache_root=tmp_path, now=lambda: now[0], cycle_scoped=True)
    store.sync_cycle_topics({"state:example"})
    path = tmp_path / state_provider.STORAGE_FILENAME

    def patch(score):
        store.invoke("patch", {"namespace": "example", "data": {"score": score}}, from_page=True)

    patch(1)
    now[0] += .8
    patch(2)
    assert hub.get("state:example")["value"]["data"] == {"score": 2}
    assert store.next_wake_at() == 11 and not path.exists()
    now[0] = 11.
    store.on_wake()
    assert store.next_wake_at() is None
    assert json.loads(path.read_text())["namespaces"]["example"]["data"] == {"score": 2}
    patch(3)
    store.sync_cycle_topics(set())
    assert json.loads(path.read_text())["namespaces"]["example"]["data"] == {"score": 3}
    with pytest.raises(state_provider.StateOfflineError):
        patch(4)
    store.sync_cycle_topics({"state:example"})
    patch(5)
    store.close()
    assert json.loads(path.read_text())["namespaces"]["example"]["data"] == {"score": 5}


def test_state_store_actions_persistence_daily_reset_countdown_and_limits(tmp_path: Path) -> None:
    mono = [100.0]
    # 2026-06-15 23:59:50 local time
    dt_start = datetime(2026, 6, 15, 23, 59, 50)
    wall = [dt_start.timestamp()]

    hub = feeds_mod.FeedHub(now=lambda: mono[0], wall=lambda: wall[0])
    store = state_provider.StateStoreProvider(
        hub,
        cache_root=tmp_path,
        now=lambda: mono[0],
        wall=lambda: wall[0],
    )

    # 1. Generic actions: increment/decrement with clamp, toggle, cycle, patch, reset.
    res = store.invoke("increment", {"namespace": "water", "field": "cups", "step": 2, "min": 0, "max": 8})
    assert res["data"] == {"cups": 2}
    assert hub.get("state:water")["state"] == "ready"
    assert hub.get("state:water")["value"]["data"] == {"cups": 2}

    store.invoke("next", {"namespace": "water", "field": "cups", "step": 10, "max": 8})
    assert store.get_state("water")["data"]["cups"] == 8
    store.invoke("decrement", {"namespace": "water", "field": "cups", "step": 3, "min": 0})
    assert store.get_state("water")["data"]["cups"] == 5

    store.invoke("toggle", {"namespace": "water"})
    assert store.get_state("water")["data"]["active"] is True
    store.invoke("primary", {"namespace": "water"})
    assert store.get_state("water")["data"]["active"] is False

    store.invoke("cycle", {"namespace": "water", "field": "unit", "choices": ["ml", "cup", "L"]})
    assert store.get_state("water")["data"]["unit"] == "ml"
    store.invoke("cycle", {"namespace": "water", "field": "unit", "choices": ["ml", "cup", "L"]})
    assert store.get_state("water")["data"]["unit"] == "cup"

    # 2. Configure `daily_reset` rule and verify next_wake_at + midnight rollover.
    store.patch_state("water", {"rules": {"daily_reset": ["cups"], "reset_values": {"cups": 0}}})
    wake = store.next_wake_at()
    assert wake is not None
    assert 9.0 <= (wake - mono[0]) <= 12.0  # ~10 seconds until 2026-06-16 00:00:00

    # Advance past local midnight and call on_wake().
    mono[0] += 15.0
    wall[0] += 15.0
    store.on_wake()
    after_mid = store.get_state("water")
    assert after_mid["data"]["cups"] == 0
    assert after_mid["data"]["unit"] == "cup"  # non-reset field preserved!
    assert after_mid["rules"]["last_day"] == "2026-06-16"
    assert hub.get("state:water")["value"]["data"]["cups"] == 0

    # 3. Persistence across restart (loads from disk & publishes to a brand new FeedHub).
    hub2 = feeds_mod.FeedHub(now=lambda: mono[0], wall=lambda: wall[0])
    store2 = state_provider.StateStoreProvider(
        hub2,
        cache_root=tmp_path,
        now=lambda: mono[0],
        wall=lambda: wall[0],
    )
    assert store2.get_state("water")["data"]["unit"] == "cup"
    assert hub2.get("state:water")["state"] == "ready"
    assert hub2.get("state:water")["value"]["data"]["unit"] == "cup"

    # 4. Background countdown auto-expiry via real ProviderManager scheduler!
    real_hub = feeds_mod.FeedHub()
    mgr = caps_mod.ProviderManager(real_hub, cache_root=tmp_path / "real")
    try:
        real_store = mgr.register(state_provider.StateStoreProvider(real_hub, cache_root=tmp_path / "real"))
        mgr.invoke("state", "start_countdown", {
            "namespace": "tea",
            "duration_s": 0.08,
            "patch": {"brewing": True, "label": "泡茶中"},
            "on_expire": {"brewing": False, "label": "茶好了"},
        })
        assert real_hub.get("state:tea")["value"]["data"]["brewing"] is True

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            val = real_hub.get("state:tea")["value"]
            if val and val["data"].get("brewing") is False:
                break
            time.sleep(0.02)
        final = real_store.get_state("tea")
        assert final["data"] == {"brewing": False, "label": "茶好了"}
        assert "countdown" not in final["rules"]
    finally:
        mgr.close()

    # 5. Limits: invalid slug, depth > 6, size > 16 KiB, max 32 namespaces.
    for bad_ns in ("", "../bad", "BAD/SLUG", "a" * 33):
        with pytest.raises(state_provider.StateError):
            store2.set_state(bad_ns, {"x": 1})

    deep: Any = 1
    for _ in range(8):
        deep = {"n": deep}
    with pytest.raises(state_provider.StateError):
        store2.set_state("deep_test", {"root": deep})

    with pytest.raises(state_provider.StatePayloadTooLarge):
        store2.set_state("huge_test", {"blob": "x" * (state_provider.MAX_NAMESPACE_BYTES + 100)})

    # Fill up to 32 namespaces (water is already #1).
    for i in range(state_provider.MAX_NAMESPACES - 1):
        store2.set_state(f"ns_{i}", {"i": i})
    with pytest.raises(state_provider.StateLimitReached):
        store2.set_state("overflow_ns", {"x": 1})

    # Clearing one frees a slot and sets FeedHub topic to empty.
    cleared = store2.delete_state("ns_0")
    assert cleared["cleared"] is True and cleared["exists"] is False
    assert hub2.get("state:ns_0")["state"] == "empty"
    store2.set_state("overflow_ns", {"x": 1})
    assert store2.get_state("overflow_ns")["exists"] is True


# --- TimerProvider -------------------------------------------------------------------------------

def test_sdk_intervals_skip_sleep_and_stop_at_deadline():
    from neos75screen.live.intervals import Stage, advance

    stages = [Stage("move", "运动", 2000), Stage("rest", "恢复", 1000)]
    assert advance(stages, 0, 2000, 1999, repeat=False) == (0, 2000, {})
    assert advance(stages, 0, 2000, 2000, repeat=False) == (0, None, {"move": 1})
    assert advance(stages, 0, 2000, 3000000, repeat=True) == (0, 3002000, {"move": 1000, "rest": 1000})
    with pytest.raises(ValueError):
        advance([Stage("bad", "", 0)], 0, 0, 1, repeat=True)


def test_timer_provider_lifecycle_persistence_wake_and_status_link(tmp_path: Path) -> None:
    mono = [500.0]
    wall = [1800000000.0]
    linked_events: list[dict[str, Any] | None] = []

    hub = feeds_mod.FeedHub(now=lambda: mono[0], wall=lambda: wall[0])
    tp = timer_provider.TimerProvider(
        hub,
        cache_root=tmp_path,
        now=lambda: mono[0],
        wall=lambda: wall[0],
        on_status_link=linked_events.append,
    )

    # Default state is `ready`, NEVER auto-starts!
    env = hub.get("timer")
    assert env["state"] == "ready"
    val = env["value"]
    assert val["state"] == "ready"
    assert val["phase"] == "work"
    assert val["phase_label"] == "专注"
    assert val["round"] == 1 and val["rounds"] == 4
    assert val["total_ms"] == 25 * 60_000 and val["remaining_ms"] == 25 * 60_000
    assert val["end_at_ms"] is None
    assert val["completed_rounds"] == 0
    assert tp.next_wake_at() is None
    assert linked_events == []

    # inc/dec when ready adjusts by +/-5 min, clamped 1..90 min.
    r = tp.invoke("inc")
    assert r["remaining_ms"] == 30 * 60_000 and r["total_ms"] == 30 * 60_000
    r = tp.invoke("dec")
    assert r["remaining_ms"] == 25 * 60_000

    # Enable link_status, then toggle -> running pushes focus status!
    tp.configure({**tp.default_config(), "link_status": True})
    assert linked_events == []  # still ready -> does not push status yet
    r = tp.invoke("toggle")
    assert r["state"] == "running"
    assert r["end_at_ms"] == int(round((wall[0] + 25 * 60) * 1000))
    assert linked_events[-1] is not None and linked_events[-1]["mode"] == "focus"
    assert tp.next_wake_at() == pytest.approx(mono[0] + 25 * 60.0)

    # While running, inc/dec adjusts by +/-1 min.
    mono[0] += 60.0
    wall[0] += 60.0
    r = tp.invoke("inc")
    assert r["remaining_ms"] == 25 * 60_000

    # Pause freezes remaining_ms and clears linked focus status.
    mono[0] += 10.0
    wall[0] += 10.0
    r = tp.invoke("pause")
    assert r["state"] == "paused"
    assert r["remaining_ms"] == 25 * 60_000 - 10_000
    assert r["end_at_ms"] is None
    assert linked_events[-1] is None
    assert tp.next_wake_at() is None

    # Page options `configure` must NOT clobber an actively paused/running countdown!
    tp.apply_page_options({"work": "40", "break": "8"})
    st = hub.get("timer")["value"]
    assert st["state"] == "paused"
    assert st["remaining_ms"] == 25 * 60_000 - 10_000
    assert st["work"] == 40 and st["break"] == 8

    # Resume -> restart -> still running with exact remaining wall time!
    tp.invoke("toggle")
    assert hub.get("timer")["value"]["state"] == "running"

    mono[0] += 30.0
    wall[0] += 30.0
    hub2 = feeds_mod.FeedHub(now=lambda: mono[0], wall=lambda: wall[0])
    tp2 = timer_provider.TimerProvider(
        hub2,
        cache_root=tmp_path,
        now=lambda: mono[0],
        wall=lambda: wall[0],
        on_status_link=linked_events.append,
    )
    resumed = hub2.get("timer")["value"]
    assert resumed["state"] == "running"
    assert resumed["remaining_ms"] == 25 * 60_000 - 40_000

    # Advance past expiry -> on_wake transitions running -> finished & increments completed_rounds.
    mono[0] += 25 * 60.0
    wall[0] += 25 * 60.0
    tp2.on_wake()
    fin = hub2.get("timer")["value"]
    assert fin["state"] == "finished"
    assert fin["remaining_ms"] == 0
    assert fin["completed_rounds"] == 1
    assert linked_events[-1] is None  # status cleared on finish!

    # Toggle from `finished` starts next stage (`break`, 8 min).
    r = tp2.invoke("toggle")
    assert r["state"] == "running"
    assert r["phase"] == "break" and r["phase_label"] == "短休"
    assert r["stage_index"] == 1 and r["round"] == 1
    assert r["total_ms"] == 8 * 60_000

    # Reset current stage -> ready (stage 1); second reset while ready on stage > 0 -> back to round 1 stage 0!
    r = tp2.invoke("reset")
    assert r["state"] == "ready" and r["stage_index"] == 1
    r = tp2.invoke("reset")
    assert r["state"] == "ready" and r["stage_index"] == 0 and r["completed_rounds"] == 0

    # Skip advances stage cleanly.
    r = tp2.invoke("skip")
    assert r["state"] == "ready" and r["phase"] == "break" and r["stage_index"] == 1

    # Restart after offline expiry with auto_advance=True rolls forward cleanly.
    tp2.configure({**tp2.default_config(), "work": 10, "break": 5, "long": 15, "rounds": 2, "auto_advance": True})
    tp2.invoke("clear")
    tp2.invoke("start")
    # Jump 12 minutes forward -> past 10m work, 2m into 5m short break (3m left)!
    mono[0] += 12 * 60.0
    wall[0] += 12 * 60.0
    hub3 = feeds_mod.FeedHub(now=lambda: mono[0], wall=lambda: wall[0])
    timer_provider.TimerProvider(hub3, cache_root=tmp_path, now=lambda: mono[0], wall=lambda: wall[0])
    rolled = hub3.get("timer")["value"]
    assert rolled["state"] == "running"
    assert rolled["phase"] == "break"
    assert rolled["completed_rounds"] == 1
    assert abs(rolled["remaining_ms"] - 3 * 60_000) <= 50

    # Real ProviderManager background wake for a short timer even with zero subscribed pages.
    real_hub = feeds_mod.FeedHub()
    mgr = caps_mod.ProviderManager(real_hub, cache_root=tmp_path / "bg")
    try:
        bg_timer = mgr.register(timer_provider.TimerProvider(real_hub, cache_root=tmp_path / "bg"))
        # Start a normal timer, then shorten end_wall_ms slightly in-memory to 80ms for fast real-clock test.
        mgr.invoke("timer", "start")
        with bg_timer._lock:
            bg_timer._end_wall_ms = time.time() * 1000.0 + 80.0
        mgr.notify_schedule()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if real_hub.get("timer")["value"]["state"] == "finished":
                break
            time.sleep(0.02)
        assert real_hub.get("timer")["value"]["state"] == "finished"
        assert real_hub.get("timer")["value"]["completed_rounds"] == 1
    finally:
        mgr.close()


# --- catalog.py & WidgetRunner action/foreground hooks -------------------------------------------

def test_catalog_parses_actions_and_control_and_runner_push_action(tmp_path: Path) -> None:
    by_name = {w["name"]: w for w in catalog.widgets()}
    pomo = by_name["neos_pomodoro"]
    assert pomo["control"] == "timer"
    assert [a["id"] for a in pomo["actions"]] == ["toggle", "reset", "dec", "inc", "skip"]

    onair = by_name["neos_onair"]
    assert onair["control"] is None
    assert [a["id"] for a in onair["actions"]] == ["next", "prev"]

    keymap = by_name["neos_keymap"]
    assert keymap["control"] is None
    assert [a["id"] for a in keymap["actions"]] == ["next", "prev"]

    clock = by_name["neos_clock"]
    assert clock["control"] is None
    assert clock["actions"] == []

    # Custom page with compact dict actions & `data-control="state:water"`.
    custom_html = tmp_path / "water_tracker.html"
    custom_html.write_text(
        '<!doctype html><html><head>'
        '<meta name="neos75:title" content="喝水记录">'
        """<meta name="neos75:actions" content='{"primary": "喝一杯", "secondary": "清零"}'>"""
        '</head><body data-feeds="state:water" data-control="state:water"></body></html>',
        encoding="utf-8",
    )
    info = catalog.describe("water_tracker", custom_html, [tmp_path])
    assert info["control"] == "state:water"
    assert info["actions"] == [
        {"id": "primary", "label": "喝一杯", "triggers": ["screen:primary"]},
        {"id": "secondary", "label": "清零", "triggers": ["screen:secondary"]},
    ]

    # WidgetRunner push_action() delivers in DATA.frame.actions and wakes immediately.
    w_onair = library.resolve(["neos_onair"])[0]
    fg_events: list[tuple[library.Widget | None, bool]] = []
    runner = WidgetRunner(
        [w_onair],
        out_dir=tmp_path / "out",
        on_foreground_change=lambda w, active: fg_events.append((w, active)),
        log=lambda *_: None,
    )
    runner._notify_foreground_change(w_onair, True)
    runner._notify_foreground_change(w_onair, True)  # deduplicated
    assert fg_events == [(w_onair, True)]

    first_frame = runner._active_frame(w_onair, 1.0)
    assert not first_frame.get("actions")
    assert "actions" not in first_frame
    runner._wake.clear()
    assert runner.push_action({"action": "next", "trigger": "screen:primary"}) is True
    assert runner._wake.is_set()
    second_frame = runner._active_frame(w_onair, 1.1)
    assert second_frame["actions"] == [{"action": "next", "trigger": "screen:primary"}]
    # Consumed once!
    third_frame = runner._active_frame(w_onair, 1.2)
    assert not third_frame.get("actions")
    assert "actions" not in third_frame

    # Hidden runner rejects push_action and notifies foreground inactive.
    runner._on_visibility(SimpleNamespace(visible=False))
    assert runner.push_action({"action": "next"}) is False
    assert fg_events[-1] == (w_onair, False)


# --- ActionRouter -> Engine -> HTTP Server -> CLI End-to-End -------------------------------------

def test_engine_http_and_cli_stateful_runtime_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)
    monkeypatch.setattr(library, "LIBRARY_DIRS", [*library.LIBRARY_DIRS[:2], custom_dir])

    # Zero-Python custom stateful page using `data-feeds="state:{ns}"` & `data-control="state:{ns}"`!
    water_page = custom_dir / "my_counter.html"
    water_page.write_text(
        '<!doctype html><html><head>'
        '<meta name="neos75:title" content="计数器">'
        """<meta name="neos75:actions" content='[{"id":"increment","label":"+1","triggers":["screen:primary","media:play_pause"]},{"id":"reset","label":"归零","triggers":["screen:secondary"]}]'>"""
        '</head><body data-feeds="state:{ns}" data-control="state:{ns}"></body></html>',
        encoding="utf-8",
    )

    engine = Engine(
        Settings(run_on_start=False),
        fake=True,
        config=tmp_path / "pages.json",
        settings_path=tmp_path / "settings.json",
        log_stdout=False,
    )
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

        # 1. Header-only auth enforced on all 3 new API groups + 16 KiB body limit on /api/widget/state.
        st_act, _ = raw_dispatch("POST", f"/api/screen/action?token={svc.token}", b'{"action":"toggle"}')
        assert st_act == 401
        st_cap, _ = raw_dispatch("POST", f"/api/capabilities/timer/action?token={svc.token}", b'{"action":"toggle"}')
        assert st_cap == 401
        st_state, _ = raw_dispatch("GET", f"/api/widget/state/water?token={svc.token}")
        assert st_state == 401
        big_state = b'{"blob":"' + (b"a" * (state_provider.MAX_NAMESPACE_BYTES + 64)) + b'"}'
        st_big, _ = raw_dispatch("PUT", "/api/widget/state/water", big_state, token=svc.token)
        assert st_big == 413

        # 2. Capabilities list includes `state` and `timer`, and NO privileged `input` borrowing capability.
        # Because DEFAULT_PAGES has no `neos_pomodoro` yet, `timer` starts strictly offline (409 on action).
        caps = {c["name"]: c for c in api.get("/api/capabilities")["capabilities"]}
        assert {"state", "timer"} <= set(caps)
        assert "input" not in caps
        assert caps["timer"]["in_cycle"] is False
        assert caps["timer"]["state"] == "idle"
        with pytest.raises(ApiFailure) as e_off:
            api.post("/api/capabilities/timer/action", {"action": "start"})
        assert e_off.value.status == 409

        # Add `neos_pomodoro`, custom stateful `my_counter?ns=coffee`, and `neos_onair` into the knob cycle.
        api.put("/api/pages", {"pages": ["neos_pomodoro", "my_counter?ns=coffee", "neos_onair"]})
        caps_online = {c["name"]: c for c in api.get("/api/capabilities")["capabilities"]}
        assert caps_online["timer"]["in_cycle"] is True
        assert caps_online["timer"]["timer"]["state"] == "ready"

        # 3. Foreground `neos_pomodoro` -> reserved `screen:*` actions route straight to TimerProvider!
        w_pomo = library.resolve(["neos_pomodoro"])[0]
        engine._on_foreground_change(w_pomo, True)

        # Unrelated OS triggers like media:play_pause or key:w are never bound or intercepted.
        res_ignored = api.post("/api/screen/action", {"trigger": "media:play_pause"})
        assert res_ignored["dispatched"] is False
        assert engine.feeds.get("timer")["value"]["state"] == "ready"

        # Dedicated `screen:primary` ALWAYS works!
        res_start = api.post("/api/screen/action", {"trigger": "screen:primary"})
        assert res_start["dispatched"] is True
        assert res_start["action"] == "toggle"
        assert res_start["control"] == "timer"
        assert engine.feeds.get("timer")["value"]["state"] == "running"

        # Legacy knob `page_input` maps press -> `screen:primary` -> `toggle` -> paused!
        assert engine._page_input("screen", "press") is True
        assert engine.feeds.get("timer")["value"]["state"] == "paused"

        # Dedicated `screen_trigger` callback on Engine's KnobMapper routes `screen:primary` -> running!
        engine.knobs._screen_trigger("screen:primary")  # type: ignore[misc]
        assert engine.feeds.get("timer")["value"]["state"] == "running"

        # Direct capability action API + 404/400 checks.
        res_reset = api.post("/api/capabilities/timer/action", {"action": "reset"})
        assert res_reset["ok"] is True and res_reset["result"]["state"] == "ready"
        with pytest.raises(ApiFailure) as e404:
            api.post("/api/capabilities/nope/action", {"action": "toggle"})
        assert e404.value.status == 404
        with pytest.raises(ApiFailure) as e400:
            api.post("/api/capabilities/timer/action", {"action": "nonexistent_action"})
        assert e400.value.status == 400

        # 4. Foreground custom stateful page (`data-control="state:{ns}"` with `?ns=coffee`) -> zero Python!
        w_counter = library.Widget(water_page.resolve(), "ns=coffee")
        engine._on_foreground_change(w_counter, True)
        res_inc = api.post("/api/screen/action", {"trigger": "screen:primary"})
        assert res_inc["dispatched"] is True
        assert res_inc["control"] == "state:coffee"
        assert api.get("/api/widget/state/coffee")["data"] == {"count": 1}

        # 5. Foreground pure-page interactive widget (`neos_onair`, no `data-control`) -> pushes to runner!
        pushed_events: list[dict] = []
        engine._runner = SimpleNamespace(push_action=lambda ev: (pushed_events.append(ev) or True))  # type: ignore[assignment]
        w_onair = library.resolve(["neos_onair"])[0]
        engine._on_foreground_change(w_onair, True)
        res_onair = api.post("/api/screen/action", {"action": "next"})
        assert res_onair["dispatched"] is True and res_onair["control"] is None
        assert pushed_events == [{"action": "next"}]
        engine._runner = None

        # 6. HTTP /api/widget/state/{ns} GET / PUT / PATCH / DELETE.
        put_res = api.put("/api/widget/state/habits", {"data": {"done": 1}, "rules": {"daily_reset": ["done"]}})
        assert put_res["data"] == {"done": 1} and put_res["rules"]["daily_reset"] == ["done"]
        patch_res = api.request("PATCH", "/api/widget/state/habits", {"streak": 5})
        assert patch_res["data"] == {"done": 1, "streak": 5}
        assert "habits" in api.get("/api/widget/state")["namespaces"]
        del_res = api.delete("/api/widget/state/habits")
        assert del_res["cleared"] is True and del_res["exists"] is False

        # 7. CLI end-to-end: `screen action`, `capability action`, `state get|set|patch|clear`.
        engine._on_foreground_change(w_pomo, True)
        assert ctl.main(["screen", "action", "toggle", "--json"]) == 0
        cli_scr = json.loads(capsys.readouterr().out)
        assert cli_scr["dispatched"] is True and engine.feeds.get("timer")["value"]["state"] == "running"

        assert ctl.main(["capability", "action", "timer", "inc", "--params", '{"minutes": 2}', "--json"]) == 0
        cli_cap = json.loads(capsys.readouterr().out)
        assert cli_cap["ok"] is True and cli_cap["result"]["remaining_ms"] > 26 * 60_000

        assert ctl.main(["state", "set", "desk_notes", '{"cups": 2}', "--rules", '{"daily_reset": ["cups"]}', "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"] == {"cups": 2}

        assert ctl.main(["state", "patch", "desk_notes", "goal=8", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"] == {"cups": 2, "goal": 8}

        assert ctl.main(["state", "get", "desk_notes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"] == {"cups": 2, "goal": 8}

        assert ctl.main(["state", "clear", "desk_notes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["exists"] is False

        # 8. Regression: page options (including link_status) <-> TimerProvider <-> PUT /api/capabilities/timer sync!
        api.post("/api/capabilities/timer/action", {"action": "clear"})
        w_pomo_custom = library.resolve(["neos_pomodoro?work=30&auto=1&link_status=1"])[0]
        engine._on_foreground_change(w_pomo_custom, True)
        t_cfg = engine.feeds.get("timer")["value"]
        assert t_cfg["work"] == 30 and t_cfg["auto_advance"] is True
        assert engine.capabilities.configs()["timer"]["link_status"] is True
        # Resetting page options back to default (empty query) resets work=25, auto_advance=False, link_status=False!
        w_pomo_default = library.resolve(["neos_pomodoro"])[0]
        engine._on_foreground_change(w_pomo_default, True)
        t_reset = engine.feeds.get("timer")["value"]
        assert t_reset["work"] == 25 and t_reset["auto_advance"] is False
        assert engine.capabilities.configs()["timer"]["link_status"] is False
        assert engine.capabilities.configs()["timer"]["work"] == 25
        assert engine.capabilities.configs()["timer"]["auto_advance"] is False

        # 9. Reversible Fn-layer screen control preset over VIA HTTP API & CLI (fake keyboard)!
        pre_st = api.get("/api/keyboard/via/screen-preset")
        assert pre_st["status"] == "inactive"
        assert pre_st["available_count"] == 8 and pre_st["applied_count"] == 0 and pre_st["custom_count"] == 0
        # Simulate user manually customizing Fn+Home (1, 14) to 'A' (0x0004) before applying preset.
        api.put("/api/keyboard/via/key", {"layer": 1, "row": 1, "col": 14, "keycode": 0x0004})
        applied = api.post("/api/keyboard/via/screen-preset/apply", {})
        assert applied["status"] == "active"
        assert applied["applied_count"] == 7 and applied["custom_count"] == 1
        assert "fn_home" in applied["skipped"]
        via_now = api.get("/api/keyboard/via")
        assert via_now["keymap"][1][5][9] == 0x6B  # Fn + 圆键 -> F16 (screen:primary)
        assert via_now["keymap"][1][5][8] == 0x6C  # Fn + 屏幕旋钮按下 -> F17 (screen:secondary)
        assert via_now["encoders"][1][1]["ccw"] == 0x6D  # Fn + 屏幕旋钮逆转 -> F18 (screen:prev)
        assert via_now["encoders"][1][1]["cw"] == 0x6E   # Fn + 屏幕旋钮顺转 -> F19 (screen:next)
        assert via_now["keymap"][1][1][14] == 0x0004     # User's custom Fn+Home preserved!
        assert via_now["screen_preset"]["status"] == "active"

        # Later manual edit on Fn+, (4, 8) must be preserved during safe restore!
        api.put("/api/keyboard/via/key", {"layer": 1, "row": 4, "col": 8, "keycode": 0x0005})
        assert ctl.main(["kb", "preset", "restore", "--json"]) == 0
        restored = json.loads(capsys.readouterr().out)
        assert "fn_comma" in restored["conflicts"]
        via_after = api.get("/api/keyboard/via")
        assert via_after["keymap"][1][5][9] == 0x0001    # Restored to transparent
        assert via_after["encoders"][1][1]["cw"] == 0x7E0F  # Restored to LCD+
        assert via_after["keymap"][1][4][8] == 0x0005    # Later manual edit preserved!
        assert via_after["keymap"][1][1][14] == 0x0004   # Pre-existing manual edit still preserved!
        # Force restore clears remaining conflict.
        assert ctl.main(["kb", "preset", "restore", "--force", "--json"]) == 0
        forced = json.loads(capsys.readouterr().out)
        assert forced["conflicts"] == [] and forced["can_restore"] is False
        assert api.get("/api/keyboard/via")["keymap"][1][4][8] == 0x0001
    finally:
        svc.shutdown()
        thread.join(15)


def test_scheduler_nanosecond_clock_never_misses_due_wakes(tmp_path: Path) -> None:
    """Strictly-advancing nanosecond clocks (as on macOS) must immediately fire overdue/exact wakes without spinning."""
    ticks = [0]

    def nano_now() -> float:
        ticks[0] += 1
        return 1000.0 + ticks[0] * 1e-6

    wall = [1800000000.0]
    hub = feeds_mod.FeedHub(now=nano_now, wall=lambda: wall[0])
    mgr = caps_mod.ProviderManager(hub, cache_root=tmp_path, now=nano_now)
    try:
        tp = mgr.register(timer_provider.TimerProvider(hub, cache_root=tmp_path, now=nano_now, wall=lambda: wall[0]))
        st = mgr.register(state_provider.StateStoreProvider(hub, cache_root=tmp_path, now=nano_now, wall=lambda: wall[0]))

        mgr.invoke("timer", "start")
        mgr.invoke("state", "start_countdown", {
            "namespace": "nano",
            "duration_s": 5.0,
            "patch": {"done": False},
            "on_expire": {"done": True},
        })
        # Advance wall clock to exact boundary (delta == 0.0) and slightly past (delta < 0).
        wall[0] += 5.0
        assert "state" in mgr.process_due_wakes()
        assert st.get_state("nano")["data"]["done"] is True

        wall[0] += 25 * 60.0
        assert "timer" in mgr.process_due_wakes()
        assert hub.get("timer")["value"]["state"] == "finished"

        # Overdue daily_reset also returns wake < now and fires immediately.
        st.set_state("daily", {"data": {"cups": 4}, "rules": {"daily_reset": ["cups"]}})
        wall[0] += 86400.0
        wake = st.next_wake_at()
        assert wake is not None and wake < nano_now()
        assert "state" in mgr.process_due_wakes()
        assert st.get_state("daily")["data"]["cups"] == 0
    finally:
        mgr.close()


def test_cycle_removal_kills_stateful_backends_and_prevents_orphan_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pages removed from the knob cycle must be killed offline immediately; re-adding re-enables them cleanly."""
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)
    monkeypatch.setattr(library, "LIBRARY_DIRS", [*library.LIBRARY_DIRS[:2], custom_dir])

    tea_page = custom_dir / "my_tea.html"
    tea_page.write_text(
        '<!doctype html><html><head><meta name="neos75:title" content="泡茶">'
        '</head><body data-feeds="state:{ns}" data-control="state:{ns}"></body></html>',
        encoding="utf-8",
    )

    config_path = tmp_path / "pages.json"
    settings_path = tmp_path / "settings.json"
    engine = Engine(
        Settings(run_on_start=False),
        fake=True,
        config=config_path,
        settings_path=settings_path,
        log_stdout=False,
    )
    try:
        # 1. Add pomodoro, two custom stateful namespaces (`tea` & `water`), coverflow, and calendar into knob cycle.
        engine.set_pages([
            "neos_pomodoro?link_status=1",
            "my_tea?ns=tea",
            "my_tea?ns=water",
            "neos_cover",
            "neos_calendar",
        ])

        timer_prov = engine.capabilities.get("timer")
        state_prov = engine.capabilities.get("state")
        hist_prov = engine.capabilities.get("media_history")
        cal_prov = engine.capabilities.get("calendar")
        assert isinstance(timer_prov, caps_mod.FeedProvider) and timer_prov.name == "timer"
        assert isinstance(state_prov, caps_mod.FeedProvider) and state_prov.name == "state"
        assert engine.providers.owners["focus.timer@1"] == "screen-clock"
        assert engine.providers.owners["page.state@1"] is None
        assert hist_prov is not None and cal_prov is not None

        # Start pomodoro with link_status -> running, timer_state.json written, status sign linked, scheduler armed.
        engine._on_foreground_change(library.resolve(["neos_pomodoro?link_status=1"])[0], True)
        engine.invoke_capability("timer", "start")
        assert engine.feeds.get("timer")["value"]["state"] == "running"
        assert engine.feeds.get("status")["state"] == "ready"
        assert engine.feeds.get("status")["value"]["mode"] == "focus"
        assert timer_prov.next_wake_at() is not None
        timer_file = engine.state_dir / timer_provider.STORAGE_FILENAME  # type: ignore[operator]
        assert timer_file.is_file()

        # Start background countdown on `state:tea`, daily_reset on `state:water`.
        engine.invoke_capability("state", "start_countdown", {
            "namespace": "tea",
            "duration_s": 0.15,
            "patch": {"brewing": True},
            "on_expire": {"brewing": False, "done": True},
        })
        engine.widget_state_set("water", {"data": {"cups": 3}, "rules": {"daily_reset": ["cups"]}})
        assert engine.feeds.get("state:tea")["state"] == "ready"
        assert "countdown" in engine.widget_state_get("tea")["rules"]

        # Seed media_history and calendar while in cycle.
        engine.capabilities.on_media_track({
            "has_media": True, "title": "InCycle Song", "artist": "Art", "album": "Alb", "app": "Spotify",
        })
        assert hist_prov.status()["count"] == 1
        engine.feeds.publish_provider("calendar", {"source": "system", "days": ["2026-12-13"], "items": [{"title": "Private"}]})
        assert engine.feeds.get("calendar")["state"] == "ready"

        # 2. Removing runner demand (e.g. keyboard unplugged / Page 5 upload) while page STAYS in cycle must NOT kill timer.
        engine.capabilities.sync_demand(set())
        assert engine.feeds.get("timer")["value"]["state"] == "running"
        assert timer_prov.next_wake_at() is not None

        # 3. Remove pomodoro, `my_tea?ns=tea`, `neos_cover`, and `neos_calendar` from knob cycle (keep `my_tea?ns=water`).
        engine.set_pages(["my_tea?ns=water"])

        # Timer is IMMEDIATELY killed: offline, reset to ready, disk file deleted, linked status cleared, no wake scheduled!
        assert timer_prov.status()["in_cycle"] is False
        assert timer_prov.status()["state"] == "idle"
        assert timer_prov.next_wake_at() is None
        assert engine.feeds.get("timer")["state"] == "empty"
        assert engine.feeds.get("status")["state"] == "empty"
        assert not timer_file.exists()
        with pytest.raises(caps_mod.CapabilityOfflineError):
            engine.invoke_capability("timer", "start")

        # `state:tea` countdown is IMMEDIATELY killed and will NEVER execute on_expire, while `state:water` remains online!
        assert "countdown" not in engine.widget_state_get("tea")["rules"]
        assert engine.feeds.get("state:tea")["state"] == "empty"
        assert engine.feeds.get("state:water")["state"] == "ready"
        with pytest.raises(caps_mod.CapabilityOfflineError):
            engine.invoke_capability("state", "start_countdown", {"namespace": "tea", "duration_s": 5})
        time.sleep(0.22)
        assert engine.widget_state_get("tea")["data"] == {"brewing": True}  # on_expire never ran!

        # `media_history` stops recording when `neos_cover` leaves the cycle.
        engine.capabilities.on_media_track({
            "has_media": True, "title": "Ignored Song", "artist": "Art", "album": "Alb", "app": "Spotify",
        })
        assert hist_prov.status()["count"] == 1
        assert hist_prov.status()["in_cycle"] is False

        # `calendar` clears private data from FeedHub immediately when removed from cycle.
        assert cal_prov.status()["in_cycle"] is False
        assert engine.feeds.get("calendar")["state"] == "empty"

        # 4. Re-adding `neos_pomodoro` and `my_tea?ns=tea` re-enables them cleanly from fresh state.
        engine.set_pages(["neos_pomodoro", "my_tea?ns=tea", "my_tea?ns=water"])
        assert timer_prov.status()["in_cycle"] is True
        assert timer_prov.status()["state"] == "ready"
        assert engine.feeds.get("timer")["value"]["state"] == "ready"
        engine.invoke_capability("timer", "start")
        assert engine.feeds.get("timer")["value"]["state"] == "running"

        engine.invoke_capability("state", "start_countdown", {"namespace": "tea", "duration_s": 30})
        assert "countdown" in engine.widget_state_get("tea")["rules"]
    finally:
        engine.close()

    # 5. Restart hygiene: leftover running timer_state.json + state:tea countdown on disk while pages.json has ONLY `neos_clock`
    #    must be killed immediately on startup with zero wakeups and zero status link side effects.
    library.save(config_path, ["neos_clock"])
    engine2 = Engine(
        Settings(run_on_start=False),
        fake=True,
        config=config_path,
        settings_path=settings_path,
        log_stdout=False,
    )
    try:
        t2 = engine2.capabilities.get("timer")
        s2 = engine2.capabilities.get("state")
        assert t2 is not None and s2 is not None
        assert t2.status()["in_cycle"] is False
        assert t2.next_wake_at() is None
        assert engine2.feeds.get("timer")["state"] == "empty"
        assert engine2.feeds.get("status")["state"] == "empty"
        assert not (engine2.state_dir / timer_provider.STORAGE_FILENAME).exists()  # type: ignore[operator]
        assert "countdown" not in engine2.widget_state_get("tea")["rules"]
        assert s2.next_wake_at() is None
    finally:
        engine2.close()


def test_runner_sync_tabs_kills_removed_page_tab_and_clears_metadata(tmp_path: Path) -> None:
    """Removing a page from WidgetRunner closes its browser tab immediately and scrubs all per-page caches."""
    w_pomo = library.resolve(["neos_pomodoro"])[0]
    w_clock = library.resolve(["neos_clock"])[0]
    runner = WidgetRunner([w_pomo, w_clock], out_dir=tmp_path / "out", log=lambda *_: None)

    closed: list[str] = []

    class _FakeTab:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def close(self) -> None:
            closed.append(self.tag)

    tabs = {w_pomo: _FakeTab("pomo"), w_clock: _FakeTab("clock")}
    runner._fps[w_pomo] = 4.0
    runner._max_fps[w_pomo] = 4.0
    runner._audio.add(w_pomo)
    runner._quality[w_pomo] = 84
    runner._input_pages.add(w_pomo)
    runner._live_options.add(w_pomo)
    runner._resolve_widget_feeds(w_pomo, "timer")

    # Remove `neos_pomodoro` from the cycle -> tab must be closed immediately and every map cleaned.
    runner.pages = [w_clock]
    runner._sync_tabs(None, tabs, {})
    assert closed == ["pomo"]
    assert w_pomo not in tabs
    assert w_pomo not in runner._fps
    assert w_pomo not in runner._max_fps
    assert w_pomo not in runner._audio
    assert w_pomo not in runner._quality
    assert w_pomo not in runner._input_pages
    assert w_pomo not in runner._live_options
    assert w_pomo not in runner._feed_specs
    assert w_pomo not in runner._feed_subs
