"""Unified Screen Actions catalog, ActionRouter routing, TriggerKeyFilter, keycodes, knobmap, and macOS hook."""
from __future__ import annotations

import json
import queue
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from neos75screen import keycodes, knob_mac, knobmap, knobpress
from neos75screen.knobmap import GestureMachine, KnobMapper
from neos75screen.knobpress import KnobInputHook, TriggerDecision, TriggerKeyFilter
from neos75screen.live import actions
from neos75screen.live.actions import (
    ALLOWED_TRIGGERS,
    SCREEN_ACTION_IDS,
    SCREEN_ACTIONS,
    SCREEN_ACTIONS_BY_ID,
    SCREEN_ACTIONS_BY_KNOBMAP_ID,
    SCREEN_ACTIONS_BY_QMK,
    SCREEN_ACTIONS_BY_SHORT_ID,
    SCREEN_ACTIONS_BY_VK,
    ActionRouter,
    normalize_page_actions,
)

DOWN, UP, SYSDOWN = 0x0100, 0x0101, 0x0104


def wait_for(check, timeout: float = 2.0) -> None:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.01)
    assert check()


# --- catalog & allowlist ---------------------------------------------------------------------------------

def test_screen_actions_catalog_contract() -> None:
    expected = [
        ("screen:primary", "primary", "屏幕确认", "屏确认", 0x6B, "F16", 0x7F, "screen_primary"),
        ("screen:secondary", "secondary", "屏幕返回", "屏返回", 0x6C, "F17", 0x80, "screen_secondary"),
        ("screen:prev", "prev", "屏幕上一项", "屏−", 0x6D, "F18", 0x81, "screen_prev"),
        ("screen:next", "next", "屏幕下一项", "屏+", 0x6E, "F19", 0x82, "screen_next"),
        ("screen:up", "up", "屏幕 ↑", "屏↑", 0x6F, "F20", 0x83, "screen_up"),
        ("screen:down", "down", "屏幕 ↓", "屏↓", 0x70, "F21", 0x84, "screen_down"),
        ("screen:left", "left", "屏幕 ←", "屏←", 0x71, "F22", 0x85, "screen_left"),
        ("screen:right", "right", "屏幕 →", "屏→", 0x72, "F23", 0x86, "screen_right"),
    ]
    assert len(SCREEN_ACTIONS) == 8
    assert [
        (a.id, a.short_id, a.name, a.short_label, a.qmk_code, a.f_key, a.win_vk, a.knobmap_id)
        for a in SCREEN_ACTIONS
    ] == expected
    assert len(SCREEN_ACTIONS_BY_ID) == len(SCREEN_ACTIONS_BY_SHORT_ID) == 8
    assert len(SCREEN_ACTIONS_BY_QMK) == len(SCREEN_ACTIONS_BY_VK) == len(SCREEN_ACTIONS_BY_KNOBMAP_ID) == 8
    assert SCREEN_ACTION_IDS == {a.id for a in SCREEN_ACTIONS}
    cat = actions.triggers_catalog()
    assert [item["id"] for item in cat["screen_actions"]] == [a.id for a in SCREEN_ACTIONS]
    assert ALLOWED_TRIGGERS == SCREEN_ACTION_IDS

    # Strict allowlist: ordinary typing, media, and unknown triggers are never intercepted.
    for forbidden in ("key:w", "key:q", "key:space", "media:play_pause", "knob:screen_press", "screen:custom"):
        assert forbidden not in ALLOWED_TRIGGERS


# --- normalize_page_actions ------------------------------------------------------------------------------

def test_normalize_page_actions_list_dict_and_limits() -> None:
    # List format + JSON string input (non-screen:* triggers ignored, knobmap aliases normalized)
    raw = json.dumps([
        {"id": "toggle", "label": "  开始 / 暂停  ", "triggers": ["screen:primary", "screen_next", "key:q", "media:play_pause", "screen:primary"]},
        {"id": "toggle", "label": "重复项"},  # duplicate id ignored
        {"id": "primary", "label": "默认触发"},  # omitted triggers -> default screen:primary
        {"id": "secondary", "label": "仅按钮", "triggers": []},  # explicit empty list preserved
        {"id": "BadUpper", "label": "无效"},
        {"id": "-bad", "label": "无效"},
        {"id": "empty_lbl", "label": "   "},
    ])
    parsed = normalize_page_actions(raw)
    assert parsed == [
        {"id": "toggle", "label": "开始 / 暂停", "triggers": ["screen:primary", "screen:next"]},
        {"id": "primary", "label": "默认触发", "triggers": ["screen:primary"]},
        {"id": "secondary", "label": "仅按钮", "triggers": []},
    ]

    # Compact dict shorthand
    compact = normalize_page_actions({
        "primary": "开始 / 暂停",
        "secondary": "重置",
        "screen:next": "加时",
        "custom_btn": "仅点击",
        "up": {"label": "跳阶段", "triggers": ["screen:up", "screen:right", "evil:key"]},
    })
    assert compact == [
        {"id": "primary", "label": "开始 / 暂停", "triggers": ["screen:primary"]},
        {"id": "secondary", "label": "重置", "triggers": ["screen:secondary"]},
        {"id": "next", "label": "加时", "triggers": ["screen:next"]},
        {"id": "custom_btn", "label": "仅点击", "triggers": []},
        {"id": "up", "label": "跳阶段", "triggers": ["screen:up", "screen:right"]},
    ]

    # Cap limits: max 16 actions, max 8 triggers per action, max 32-char label
    many = [
        {"id": f"act_{i}", "label": "长" * 40, "triggers": [a.id for a in SCREEN_ACTIONS] + ["screen:primary"]}
        for i in range(25)
    ]
    capped = normalize_page_actions(many)
    assert len(capped) == 16
    assert len(capped[0]["label"]) == 32
    assert len(capped[0]["triggers"]) == 8

    # Malformed inputs return []
    for bad in ("{broken", "", None, 123, ["not-a-dict"]):
        assert normalize_page_actions(bad) == []


# --- ActionRouter ----------------------------------------------------------------------------------------

def test_action_router_routing_and_dispatch() -> None:
    control_calls: list[tuple] = []
    page_calls: list[tuple] = []
    changes: list[int] = []
    router = ActionRouter(
        on_control=lambda target, act, meta: (control_calls.append((target, act, meta)), {"state": "running"})[1],
        on_page_action=lambda act, trig, meta: page_calls.append((act, trig, meta)),
        on_change=lambda: changes.append(1),
    )

    pomodoro_actions = [
        {"id": "toggle", "label": "开始 / 暂停", "triggers": ["screen:primary"]},
        {"id": "reset", "label": "重置", "triggers": ["screen:secondary"]},
        {"id": "skip", "label": "下一阶段", "triggers": ["screen:up"]},
    ]

    # Inactive by default: nothing intercepted, nothing dispatched
    assert router.active_vk_triggers() == {}
    assert router.resolve("screen:primary") == (None, None, None)
    assert router.dispatch("toggle") is None

    # Active foreground: ONLY the F16..F23 slots bound by this page are intercepted
    router.set_foreground(pomodoro_actions, control="timer", active=True)
    vks = router.active_vk_triggers()
    assert vks == {0x7F: "screen:primary", 0x80: "screen:secondary", 0x83: "screen:up"}
    hid = router.active_hid_triggers()
    assert hid == {(7, 0x6B): "screen:primary", (7, 0x6C): "screen:secondary", (7, 0x6F): "screen:up"}

    # screen:* triggers and direct action IDs resolve cleanly; non-screen:* keys never resolve
    assert router.resolve("toggle") == ("toggle", None, "timer")
    assert router.resolve("screen:primary") == ("toggle", "screen:primary", "timer")
    assert router.resolve("screen_primary") == ("toggle", "screen:primary", "timer")
    assert router.resolve("media:play_pause") == (None, None, None)
    assert router.resolve("key:space") == (None, None, None)

    # Dispatch to backend controller (control="timer")
    res = router.dispatch("screen:primary", knob="screen", gesture="press")
    assert res == {
        "ok": True, "dispatched": True, "action": "toggle",
        "trigger": "screen:primary", "control": "timer", "result": {"state": "running"},
    }
    assert len(control_calls) == 1 and not page_calls
    assert control_calls[0][0] == "timer" and control_calls[0][1] == "toggle"
    assert control_calls[0][2]["knob"] == "screen" and control_calls[0][2]["gesture"] == "press"

    # Switch to a pure-page interactive page (control=None)
    router.set_foreground([{"id": "next", "label": "下一状态", "triggers": ["screen:primary", "screen:next"]}],
                          control=None, active=True)
    assert router.active_vk_triggers() == {0x7F: "screen:primary", 0x82: "screen:next"}
    page_res = router.dispatch("screen:next")
    assert page_res == {"ok": True, "dispatched": True, "action": "next", "trigger": "screen:next", "control": None}
    assert len(page_calls) == 1 and page_calls[0][0] == "next" and page_calls[0][1] == "screen:next"

    # Switch to a non-interactive visible host page: nothing intercepted, dispatch is no-op
    router.set_foreground([], control=None, active=True)
    assert router.active_vk_triggers() == {}
    assert router.dispatch("screen:primary") is None

    # Hide / stock page (active=False): all triggers cleared
    router.set_foreground(pomodoro_actions, control="timer", active=False)
    assert router.active_vk_triggers() == {}
    assert router.dispatch("screen:primary") is None
    assert len(changes) >= 4


# --- TriggerKeyFilter (knobpress) ------------------------------------------------------------------------

def test_trigger_key_filter_device_match_debounce_and_passthrough() -> None:
    flt = TriggerKeyFilter()
    active = {0x7F: "screen:primary", 0x20: "key:space"}

    # Physical Neos75 press: fires once and swallows key-down, repeat, and key-up
    assert flt.handle(0x7F, DOWN, active, from_neos=True) == TriggerDecision("screen:primary", True)
    assert flt.handle(0x7F, DOWN, active, from_neos=True) == TriggerDecision(None, True)  # key-repeat debounced
    assert flt.handle(0x7F, UP, active, from_neos=True) == TriggerDecision(None, True)
    assert flt.handle(0x7F, SYSDOWN, active, from_neos=True) == TriggerDecision("screen:primary", True)
    # Foreground changes mid-press: key-up is STILL swallowed so no orphan key-up leaks
    assert flt.handle(0x7F, UP, {}, from_neos=False) == TriggerDecision(None, True)
    assert flt.held_vks == frozenset()

    # Non-Neos75 keyboard passes through completely untouched
    assert flt.handle(0x7F, DOWN, active, from_neos=False) == TriggerDecision(None, False)
    assert flt.handle(0x7F, UP, active, from_neos=False) == TriggerDecision(None, False)
    assert flt.handle(0x20, DOWN, active, from_neos=False) == TriggerDecision(None, False)

    # Injected keys always pass through untouched
    assert flt.handle(0x7F, DOWN, active, from_neos=True, injected=True) == TriggerDecision(None, False)
    assert flt.handle(0x20, UP, active, from_neos=True, injected=True) == TriggerDecision(None, False)

    # Unlisted key from Neos75 passes through untouched
    assert flt.handle(0x41, DOWN, active, from_neos=True) == TriggerDecision(None, False)

    # Optional repeatable trigger
    rep = TriggerKeyFilter(repeatable=("screen:right",))
    assert rep.handle(0x86, DOWN, {0x86: "screen:right"}, from_neos=True) == TriggerDecision("screen:right", True)
    assert rep.handle(0x86, DOWN, {0x86: "screen:right"}, from_neos=True) == TriggerDecision("screen:right", True)
    assert rep.handle(0x86, UP, {0x86: "screen:right"}, from_neos=True) == TriggerDecision(None, True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows hook")
def test_windows_hook_with_trigger_resolver_starts_and_stops_cleanly() -> None:
    triggers: list[str] = []
    hook = KnobInputHook(
        lambda knob, direction: None,
        screen_press=False,
        trigger_resolver=lambda: {0x7F: "screen:primary"},
        on_trigger=triggers.append,
    )
    hook.start()
    try:
        assert hook._thread is not None and hook._thread.is_alive()
    finally:
        hook.stop()
    # Second instance verifies both Consumer + Keyboard Raw Input registrations were cleanly removed.
    again = KnobInputHook(
        lambda knob, direction: None,
        screen_press=False,
        trigger_resolver=lambda: {0x7F: "screen:primary"},
        on_trigger=triggers.append,
    )
    again.start()
    again.stop()


# --- keycodes.py -----------------------------------------------------------------------------------------

def test_keycodes_catalog_screen_control_group_and_parse() -> None:
    # Backward compatibility for F13..F24 in BASIC and describe()
    for n in range(13, 25):
        code = 0x68 + n - 13
        assert keycodes.BASIC[code] == (f"F{n}", f"F{n}")
        assert keycodes.describe(code) == {"code": code, "label": f"F{n}", "name": f"F{n}"}

    # screen_action_describe helper
    assert keycodes.screen_action_describe(0x6B) == {
        "code": 0x6B, "label": "屏确认", "name": "屏幕确认（F16）", "action": "screen:primary",
    }
    assert keycodes.screen_action_describe(0x72) == {
        "code": 0x72, "label": "屏→", "name": "屏幕 →（F23）", "action": "screen:right",
    }
    assert keycodes.screen_action_describe(0x68) is None
    assert keycodes.screen_action_describe(0x04) is None

    # catalog() places "屏幕控制" right after "媒体与系统"
    cat = keycodes.catalog()
    group_names = [g["group"] for g in cat]
    assert group_names.index("屏幕控制") == group_names.index("媒体与系统") + 1
    screen_group = next(g for g in cat if g["group"] == "屏幕控制")
    assert screen_group["keys"] == [
        {"code": a.qmk_code, "label": a.short_label, "name": a.picker_name}
        for a in SCREEN_ACTIONS
    ]

    # parse() resolves screen action IDs, Chinese labels/names, and F-keys without breaking LCD_ENTER/LCD_RETURN
    assert keycodes.parse("screen:primary") == 0x6B
    assert keycodes.parse("screen_secondary") == 0x6C
    assert keycodes.parse("屏幕确认") == 0x6B
    assert keycodes.parse("屏确认") == 0x6B
    assert keycodes.parse("屏幕返回") == 0x6C
    assert keycodes.parse("屏返回") == 0x6C
    assert keycodes.parse("屏幕上一项") == 0x6D
    assert keycodes.parse("屏−") == 0x6D
    assert keycodes.parse("屏-") == 0x6D
    assert keycodes.parse("屏幕下一项") == 0x6E
    assert keycodes.parse("屏+") == 0x6E
    assert keycodes.parse("屏幕 ↑") == 0x6F
    assert keycodes.parse("屏幕↑") == 0x6F
    assert keycodes.parse("屏↑") == 0x6F
    assert keycodes.parse("屏↓") == 0x70
    assert keycodes.parse("屏←") == 0x71
    assert keycodes.parse("屏→") == 0x72
    assert keycodes.parse("F16") == 0x6B
    assert keycodes.parse("LCD_ENTER") == keycodes.QK_KB + 23
    assert keycodes.parse("LCD_RETURN") == keycodes.QK_KB + 22


# --- knobmap.py ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_knobmap_screen_actions_and_trigger_hook_lifecycle(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(knobmap.sys, "platform", platform)
    monkeypatch.setattr(knobmap, "PC_INPUT_SUPPORTED", True)
    # All 8 screen_* actions in ACTIONS and catalog under group "屏幕"
    cat_actions = {a["id"]: a for a in knobmap.catalog()["actions"]}
    for a in SCREEN_ACTIONS:
        assert knobmap.ACTIONS[a.knobmap_id] == (a.name, "屏幕", None)
        assert cat_actions[a.knobmap_id] == {"id": a.knobmap_id, "label": a.name, "group": "屏幕", "needs": None}
        validated = knobmap.validate({"screen": {"press": a.knobmap_id}})
        assert validated["screen"]["press"] == {"action": a.knobmap_id}
        m = GestureMachine(validated)
        assert [act.kind for act in m.press("screen")] == [a.knobmap_id]

    hooks: list[FakeHook] = []

    class FakeHook:
        def __init__(self, on_event, **options) -> None:  # noqa: ANN001, ANN003
            self.on_event = on_event
            self.options = options
            self.running = False
            hooks.append(self)

        def start(self) -> None:
            self.running = True

        def stop(self) -> None:
            self.running = False

    active_map: dict[int, str] = {0x7F: "screen:primary"}
    screen_triggers: queue.Queue = queue.Queue()
    hook_triggers: queue.Queue = queue.Queue()
    done: queue.Queue = queue.Queue()

    # All knob actions are "default", yet non-empty trigger_resolver starts the hook!
    mapper = KnobMapper(
        knobmap.default_config(),
        screen_trigger=screen_triggers.put,
        trigger_resolver=lambda: dict(active_map),
        on_trigger=hook_triggers.put,
        on_action=done.put,
        hook_factory=FakeHook,
    )
    mapper.start()
    try:
        wait_for(lambda: len(hooks) == 1 and hooks[0].running)
        expected_key = "screen_actions" if platform == "darwin" else "trigger_resolver"
        assert expected_key in hooks[0].options and "on_trigger" in hooks[0].options
        if platform == "darwin":
            assert hooks[0].options["screen_actions"] == ("primary",)
        hooks[0].options["on_trigger"]("screen:primary")
        assert hook_triggers.get(timeout=2) == "screen:primary"

        # Binding screen knob press to screen_primary routes to screen_trigger("screen:primary")
        mapper.configure({"screen": {"press": "screen_primary", "cw": "screen_next"}})
        wait_for(lambda: len(hooks) == 2 and hooks[-1].running)
        hooks[-1].on_event("screen", knobpress.PRESS)
        assert screen_triggers.get(timeout=2) == "screen:primary"
        assert done.get(timeout=2) == {"knob": "screen", "gesture": "press", "action": "screen_primary"}
        mapper.screen_turn(1)
        assert screen_triggers.get(timeout=2) == "screen:next"
        assert done.get(timeout=2) == {"knob": "screen", "gesture": "cw", "action": "screen_next"}

        # Back to all defaults + empty active triggers -> hook stops cleanly
        active_map.clear()
        mapper.configure(knobmap.default_config())
        mapper.sync_triggers(wait=2.0)
        assert not hooks[-1].running and mapper.status()["hook"] is False
    finally:
        mapper.stop()


# --- macOS knob_mac.py & KnobSupport.swift contract ------------------------------------------------------

def _pipe_peer(script: str):
    return subprocess.Popen(
        [sys.executable, "-u", "-c", script],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
    )


def test_mac_knob_hook_screen_actions_and_via_collision_avoidance(monkeypatch) -> None:
    ready = {"type": "ready", "hid": True, "tap": True, "permissions": {"input_monitoring": True, "accessibility": True}}
    rows = [
        ready,
        {"type": "trigger", "trigger": "screen:secondary", "source": "hid"},
        {"type": "trigger", "trigger": "key:q", "source": "hid"},  # non-allowlisted ignored
        {"type": "trigger", "trigger": "screen:right", "source": "hid"},
    ]
    lines = "\n".join(json.dumps(r) for r in rows)
    proc = _pipe_peer(f"import sys\nprint({lines!r})\nsys.stdin.read()")
    worker = Mock(return_value=proc)
    monkeypatch.setattr(knob_mac, "_worker", worker)

    received: queue.Queue = queue.Queue()
    errors = Mock()
    hook = knob_mac.MacKnobInputHook(
        Mock(),
        screen_press=False,
        via_keys={"cw": "f13", "ccw": "f14", "press": "f16"},
        screen_actions=[a.short_id for a in SCREEN_ACTIONS],
        on_trigger=received.put,
        on_error=errors,
    )
    try:
        hook.start()
        assert [received.get(timeout=2), received.get(timeout=2)] == ["screen:secondary", "screen:right"]
        args = worker.call_args.args
        idx = args.index("--screen-actions")
        # f16 is claimed by via_keys["press"], so "primary" MUST be excluded to avoid collision!
        assert args[idx + 1] == "secondary,prev,next,up,down,left,right"
    finally:
        hook.stop()
    errors.assert_not_called()


def test_knob_support_swift_screen_action_specs_match_python() -> None:
    swift = (Path(__file__).resolve().parents[2] / "native/macos/KnobSupport.swift").read_text(encoding="utf-8")
    block = re.search(r"let screenActionSpecs:.*?=\s*\[(.*?)\]", swift, re.S)
    assert block is not None
    found = {
        m.group(1): (int(m.group(2), 0), m.group(3))
        for m in re.finditer(r'"(\w+)":\s*\((0x[0-9A-Fa-f]+),\s*"([^"]+)"\)', block.group(1))
    }
    expected = {a.short_id: (a.qmk_code, a.id) for a in SCREEN_ACTIONS}
    assert found == expected
