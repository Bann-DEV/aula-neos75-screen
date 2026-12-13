"""Unified Screen Actions catalog, page action normalization, and routing.

Screen control actions (`screen:primary`..`screen:right`) are first-class peers of media, lighting,
macro, and system actions in VIA key remapping (`F16`–`F23`, QMK `0x6B`–`0x72`) and PC knob mapping.
Interactive pages declaratively bind to those slots via `<meta name="neos75:actions">`.

Privacy invariant: hardware interception only examines the 8 reserved `F16`–`F23` virtual keys / HID
usages from Neos75 keyboards when the active foreground page declares them.
"""
from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

ACTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_ACTIONS_PER_PAGE = 16
MAX_TRIGGERS_PER_ACTION = 8
MAX_LABEL_LENGTH = 32


@dataclass(frozen=True)
class ScreenAction:
    """One dedicated Screen Action slot exposed in VIA keycodes, knobmap, and page triggers."""

    id: str
    short_id: str
    name: str
    short_label: str
    qmk_code: int
    f_key: str
    win_vk: int
    knobmap_id: str

    @property
    def picker_name(self) -> str:
        return f"{self.name}（{self.f_key}）"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SCREEN_ACTIONS: tuple[ScreenAction, ...] = (
    ScreenAction("screen:primary", "primary", "屏幕确认", "屏确认", 0x6B, "F16", 0x7F, "screen_primary"),
    ScreenAction("screen:secondary", "secondary", "屏幕返回", "屏返回", 0x6C, "F17", 0x80, "screen_secondary"),
    ScreenAction("screen:prev", "prev", "屏幕上一项", "屏−", 0x6D, "F18", 0x81, "screen_prev"),
    ScreenAction("screen:next", "next", "屏幕下一项", "屏+", 0x6E, "F19", 0x82, "screen_next"),
    ScreenAction("screen:up", "up", "屏幕 ↑", "屏↑", 0x6F, "F20", 0x83, "screen_up"),
    ScreenAction("screen:down", "down", "屏幕 ↓", "屏↓", 0x70, "F21", 0x84, "screen_down"),
    ScreenAction("screen:left", "left", "屏幕 ←", "屏←", 0x71, "F22", 0x85, "screen_left"),
    ScreenAction("screen:right", "right", "屏幕 →", "屏→", 0x72, "F23", 0x86, "screen_right"),
)

SCREEN_ACTIONS_BY_ID: dict[str, ScreenAction] = {a.id: a for a in SCREEN_ACTIONS}
SCREEN_ACTIONS_BY_SHORT_ID: dict[str, ScreenAction] = {a.short_id: a for a in SCREEN_ACTIONS}
SCREEN_ACTIONS_BY_QMK: dict[int, ScreenAction] = {a.qmk_code: a for a in SCREEN_ACTIONS}
SCREEN_ACTIONS_BY_VK: dict[int, ScreenAction] = {a.win_vk: a for a in SCREEN_ACTIONS}
SCREEN_ACTIONS_BY_KNOBMAP_ID: dict[str, ScreenAction] = {a.knobmap_id: a for a in SCREEN_ACTIONS}
SCREEN_ACTION_IDS: frozenset[str] = frozenset(SCREEN_ACTIONS_BY_ID)
ALLOWED_TRIGGERS: frozenset[str] = SCREEN_ACTION_IDS
ALL_ALLOWLISTED_VKS: frozenset[int] = frozenset(SCREEN_ACTIONS_BY_VK)


def screen_actions_catalog() -> list[dict[str, Any]]:
    return [a.to_dict() for a in SCREEN_ACTIONS]


def triggers_catalog() -> dict[str, Any]:
    return {"screen_actions": screen_actions_catalog()}


def _clean_label(raw: object) -> str:
    return " ".join(raw.split())[:MAX_LABEL_LENGTH] if isinstance(raw, str) else ""


def _normalize_triggers(raw: object) -> list[str]:
    items = [raw] if isinstance(raw, str) else (list(raw) if isinstance(raw, (list, tuple)) else [])
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        tid = item.strip().lower()
        if tid in SCREEN_ACTIONS_BY_KNOBMAP_ID:
            tid = SCREEN_ACTIONS_BY_KNOBMAP_ID[tid].id
        if tid in ALLOWED_TRIGGERS and tid not in seen:
            seen.add(tid)
            out.append(tid)
            if len(out) >= MAX_TRIGGERS_PER_ACTION:
                break
    return out


def _parse_action_entry(
    raw_key: object,
    raw_label: object,
    raw_triggers: object = None,
    *,
    has_triggers: bool = False,
) -> tuple[str, str, list[str]] | None:
    if not isinstance(raw_key, str):
        return None
    key = raw_key.strip()
    if key in SCREEN_ACTIONS_BY_ID:
        action_id, default_triggers = SCREEN_ACTIONS_BY_ID[key].short_id, [key]
    else:
        action_id = key
        default_triggers = [f"screen:{key}"] if key in SCREEN_ACTIONS_BY_SHORT_ID else []
    if not ACTION_ID_RE.match(action_id):
        return None
    label = _clean_label(raw_label)
    if not label:
        return None
    triggers = _normalize_triggers(raw_triggers) if has_triggers and raw_triggers is not None else default_triggers
    return action_id, label, triggers


def normalize_page_actions(raw: object) -> list[dict[str, Any]]:
    """Normalize `<meta name="neos75:actions">` (list or compact dict) into validated action specs."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except ValueError:
            return []

    raw_entries: list[tuple[str, str, list[str]] | None] = []
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            if isinstance(v, str):
                raw_entries.append(_parse_action_entry(k, v))
            elif isinstance(v, Mapping):
                raw_entries.append(_parse_action_entry(k, v.get("label"), v.get("triggers"), has_triggers="triggers" in v))
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, Mapping):
                raw_entries.append(
                    _parse_action_entry(item.get("id"), item.get("label"), item.get("triggers"), has_triggers="triggers" in item)
                )
    else:
        return []

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in raw_entries:
        if entry is None or entry[0] in seen_ids:
            continue
        seen_ids.add(entry[0])
        out.append({"id": entry[0], "label": entry[1], "triggers": entry[2]})
        if len(out) >= MAX_ACTIONS_PER_PAGE:
            break
    return out


class ActionRouter:
    """Routes reserved Screen Action slots (`screen:*`) and direct UI/API actions to the foreground page."""

    def __init__(
        self,
        *,
        on_control: Callable[[str, str, dict[str, Any]], Any] | None = None,
        on_page_action: Callable[[str, str | None, dict[str, Any]], Any] | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._on_control = on_control
        self._on_page_action = on_page_action
        self._on_change = on_change
        self._actions: list[dict[str, Any]] = []
        self._control: str | None = None
        self._active: bool = False
        self._vk_snapshot: dict[int, str] = {}
        self._hid_snapshot: dict[tuple[int, int], str] = {}

    def set_handlers(
        self,
        *,
        on_control: Callable[[str, str, dict[str, Any]], Any] | None = None,
        on_page_action: Callable[[str, str | None, dict[str, Any]], Any] | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        with self._lock:
            if on_control is not None:
                self._on_control = on_control
            if on_page_action is not None:
                self._on_page_action = on_page_action
            if on_change is not None:
                self._on_change = on_change

    def set_foreground(
        self,
        actions: list[dict[str, Any]] | object,
        *,
        control: str | None = None,
        active: bool = True,
    ) -> None:
        normalized = normalize_page_actions(actions)
        clean_control = control.strip() if isinstance(control, str) and control.strip() else None
        with self._lock:
            prev = (self._actions, self._control, self._active, self._vk_snapshot, self._hid_snapshot)
            self._actions = normalized
            self._control = clean_control
            self._active = bool(active)
            self._rebuild_snapshots_locked()
            cur = (self._actions, self._control, self._active, self._vk_snapshot, self._hid_snapshot)
            cb = self._on_change if cur != prev else None
        if cb is not None:
            cb()

    def foreground(self) -> dict[str, Any]:
        with self._lock:
            return {"actions": copy.deepcopy(self._actions), "control": self._control, "active": self._active}

    def _rebuild_snapshots_locked(self) -> None:
        vk_map: dict[int, str] = {}
        hid_map: dict[tuple[int, int], str] = {}
        if self._active and self._actions:
            for spec in self._actions:
                for tid in spec.get("triggers") or ():
                    sa = SCREEN_ACTIONS_BY_ID.get(tid)
                    if sa is not None:
                        vk_map[sa.win_vk] = sa.id
                        hid_map[(7, sa.qmk_code)] = sa.id
        self._vk_snapshot = vk_map
        self._hid_snapshot = hid_map

    def active_vk_triggers(self) -> dict[int, str]:
        return dict(self._vk_snapshot)

    def active_hid_triggers(self) -> dict[tuple[int, int], str]:
        return dict(self._hid_snapshot)

    def resolve(self, trigger_or_action: str) -> tuple[str | None, str | None, str | None]:
        """Resolve a `screen:*` slot or direct action ID to `(action_id, matched_trigger, control_target)`."""
        if not isinstance(trigger_or_action, str):
            return (None, None, None)
        token = trigger_or_action.strip().lower()
        if not token:
            return (None, None, None)
        with self._lock:
            if not self._active or not self._actions:
                return (None, None, None)
            for spec in self._actions:
                if spec["id"] == token:
                    return (spec["id"], None, self._control)
            trigger = SCREEN_ACTIONS_BY_KNOBMAP_ID[token].id if token in SCREEN_ACTIONS_BY_KNOBMAP_ID else token
            if trigger in ALLOWED_TRIGGERS:
                for spec in self._actions:
                    if trigger in (spec.get("triggers") or ()):
                        return (spec["id"], trigger, self._control)
            return (None, None, None)

    def dispatch(
        self,
        trigger_or_action: str,
        *,
        knob: str | None = None,
        gesture: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve and dispatch to `on_control` (if page declares `data-control`) or `on_page_action`."""
        action_id, matched_trigger, control_target = self.resolve(trigger_or_action)
        if action_id is None:
            return None
        with self._lock:
            on_control, on_page_action = self._on_control, self._on_page_action
        meta: dict[str, Any] = {
            "action": action_id,
            "trigger": matched_trigger,
            "control": control_target,
            "source": "knob" if knob else ("trigger" if matched_trigger else "direct"),
        }
        if knob is not None:
            meta["knob"] = knob
        if gesture is not None:
            meta["gesture"] = gesture
        if params is not None:
            meta["params"] = dict(params)
        out: dict[str, Any] = {
            "ok": True,
            "dispatched": True,
            "action": action_id,
            "trigger": matched_trigger,
            "control": control_target,
        }
        if control_target is not None:
            out["result"] = on_control(control_target, action_id, meta) if on_control is not None else None
        else:
            result = on_page_action(action_id, matched_trigger, meta) if on_page_action is not None else None
            if result is not None:
                out["result"] = result
        return out
