"""Local shortcuts consume declared contract fields. Effects never invoke plugin code or write page slots."""
from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import ImageDraw, ImageFont

from ..live import contracts, library
from .companions import export_topic


# Host-only inputs use the same binding schema as plugin exports. They grant no page a session feed.
INPUTS = {
    "desktop.session@1": {"name": "电脑状态", "fields": ["inactive", "locked", "display_off", "idle", "idle_quiet"]},
    "desktop.notification@1": {"name": "收到通知", "fields": ["event"]},
}

DEFAULTS = {"enabled": False, "cooldown": 60, "shortcuts": []}
TRIGGER = {"contract": "", "source": "builtin", "field": "", "op": "eq", "value": "",
           "enter": 2, "exit": 5}


def standby_shortcut():
    return {"builtin": "standby", "name": "屏保与息屏", "enabled": False,
            "trigger": {**TRIGGER, "contract": "desktop.session@1", "field": "inactive",
                        "value": "true", "enter": 0, "exit": 0},
            "steps": [{"action": "off"}]}


def check_entry(entry):
    # Only catalog entries. Unlike library.resolve(), this never accepts arbitrary filesystem paths.
    if (not isinstance(entry, str) or not entry.isprintable() or len(entry) > 4096
            or not re.fullmatch(r"[^/\\?:]+", entry.partition("?")[0]) or entry in (".", "..")):
        raise ValueError("请选择页面库中的页面")
    return entry


def resolve_page(entry, dirs):
    name, _, query = check_entry(entry).partition("?")
    path = library.widgets(dirs).get(name)
    return library.Widget(path, query) if path and path.is_file() else None


def _integer(value, low=0, high=600):
    return type(value) is int and low <= value <= high


def _number(value):
    try:
        return not isinstance(value, bool) and math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _channel(effect):
    return "display" if effect in ("page", "saver", "off") else effect


def _validate_steps(rule, steps):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 16:
        raise ValueError("每条快捷指令需要 1 至 16 个步骤")
    locked = (rule["source"] == "builtin" and rule["contract"] == "desktop.session@1"
              and rule["field"] == "locked")
    used = set()
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("快捷指令步骤格式无效")
        effect = step.get("action")
        if locked and effect not in ("saver", "off", "wait"):
            raise ValueError("锁定时只允许息屏或使用安全屏保")
        if effect == "wait":
            if step.keys() != {"action", "seconds"} or not _integer(step["seconds"], 1, 3600):
                raise ValueError("等待时间应为 1 至 3600 秒")
            used.clear()
            continue
        if (not isinstance(effect, str) or not isinstance(step.get("target", ""), str)
                or step.keys() - {"action", "target", "seconds"}):
            raise ValueError("操作格式无效")
        if "seconds" in step and (not _integer(step["seconds"], 1, 60)
                                  or (effect != "banner" and rule["op"] != "event")):
            raise ValueError("事件操作与提醒可持续 1 至 60 秒")
        channel = _channel(effect)
        if channel in used:
            raise ValueError("两次切换画面或相同操作之间请插入等待")
        used.add(channel)
        target = step.get("target", "")
        if effect in ("page", "saver"):
            check_entry(target)
        elif effect == "banner":
            if not target.strip() or not target.isprintable() or len(target) > 100:
                raise ValueError("提醒内容需要 1 至 100 个字符")
        elif effect == "status":
            if target not in ("meeting", "focus", "onair", "away"):
                raise ValueError("状态无效")
        elif effect not in ("off", "hold") or target:
            raise ValueError("不支持的操作")
    if not used:
        raise ValueError("等待后需要添加动作")


def validate(values, current=None):
    if not isinstance(values, dict) or values.keys() - DEFAULTS.keys():
        raise ValueError("快捷指令设置无效")
    config = {**DEFAULTS, **(current or {}), **values}
    if (type(config["enabled"]) is not bool or not _integer(config["cooldown"])
            or not isinstance(config["shortcuts"], list) or len(config["shortcuts"]) > 33):
        raise ValueError("快捷指令设置无效，最多支持 32 条自建指令")
    shortcuts = []
    builtin = False
    for raw in config["shortcuts"]:
        if not isinstance(raw, dict) or raw.keys() - {"name", "enabled", "trigger", "steps", "builtin"}:
            raise ValueError("快捷指令格式无效")
        if "builtin" in raw:
            if builtin or raw["builtin"] != "standby":
                raise ValueError("无效或重复的内置指令")
            builtin = True
        item = {"enabled": True, "name": "", **raw}
        if (type(item["enabled"]) is not bool or not isinstance(item["name"], str)
                or not item["name"].isprintable() or len(item["name"]) > 48):
            raise ValueError("请检查开关和指令名称，名称最多 48 个字符")
        trigger = item.get("trigger")
        if not isinstance(trigger, dict) or trigger.keys() - TRIGGER.keys():
            raise ValueError("触发条件格式无效")
        rule = {**TRIGGER, **trigger}
        if rule["contract"] == "desktop.session@1" and rule["source"] == "builtin":
            rule.update(enter=trigger.get("enter", 0), exit=trigger.get("exit", 0))
        if (any(type(rule[k]) is not type(v) for k, v in TRIGGER.items())
                or not _integer(rule["enter"]) or not _integer(rule["exit"])):
            raise ValueError("触发条件或时间无效")
        contracts.validate(rule["contract"])
        if (not re.fullmatch(r"builtin|[a-z][a-z0-9_-]{0,47}/[a-z][a-z0-9_-]{0,47}", rule["source"])
                or not rule["field"] or len(rule["field"]) > 80 or not rule["field"].isprintable()
                or rule["op"] not in ("eq", "in", "gte", "lte", "soon", "event")
                or not rule["value"].strip() or len(rule["value"]) > 256 or not rule["value"].isprintable()
                or (rule["op"] in ("gte", "lte", "soon") and not _number(rule["value"]))):
            raise ValueError("请选择信号并填写有效的比较值")
        if rule["contract"] in INPUTS and rule["source"] == "builtin":
            if rule["field"] not in INPUTS[rule["contract"]]["fields"]:
                raise ValueError("电脑信号无效")
            if rule["field"] == "event" and rule["op"] != "event":
                raise ValueError("通知需要事件触发")
        _validate_steps(rule, item.get("steps"))
        shortcuts.append({**item, "trigger": rule, "steps": [dict(step) for step in item["steps"]]})
    if not builtin:
        retained = next((item for item in (current or {}).get("shortcuts", []) if item.get("builtin")), None)
        shortcuts.append(retained or standby_shortcut())
    if len(shortcuts) > 33:
        raise ValueError("最多支持 32 条自建指令")
    return {**config, "shortcuts": shortcuts}


@dataclass(frozen=True)
class Signal:
    topic: str
    reader: str = ""
    frame: bool = False


def resolve_signal(engine, rule, watchers=None):
    """Pin to the chosen exporter. Disabling or removing it never grants a fallback access."""
    key, source, field = rule["contract"], rule["source"], rule["field"]
    if source == "builtin":
        if key in INPUTS:
            return Signal(key, frame=True)
        spec = contracts.BUILTINS.get(key)
        if not spec or key not in engine.providers.owners or field not in spec.signals.split():
            return None
        provider = engine.capabilities.get(spec.topic)
        if provider is not None and not provider.enabled:
            return None
        return Signal(spec.topic, frame=spec.transport == "frame")
    for item in engine.registry.snapshot[1].get(key, ()):
        if item.id == source and field in item.fields:
            if watchers is not None:
                watchers.add(item.key)
            if item.running:
                return Signal(export_topic(item.key, key), item.key)
    return None


def match(rule, value, wall_ms):
    """Return a stable edge identity or None. A continuously true condition fires a banner once."""
    op, expected = rule["op"], rule["value"]
    if op == "soon":
        if not isinstance(value, list):
            return None
        starts = (row.get("start") for row in value if isinstance(row, dict))
        return min((t for t in starts if type(t) is int and 0 < t - wall_ms <= float(expected) * 60000),
                   default=None)
    if op in ("gte", "lte"):
        if _number(value) and (float(value) >= float(expected) if op == "gte" else float(value) <= float(expected)):
            return True
    elif type(value) in (str, bool, int, float):
        choices = expected.split(",") if op == "in" else [expected]
        if str(value).casefold() in (x.strip().casefold() for x in choices):
            return str(value).casefold()
    return None


@dataclass
class Edge:
    since: float = 0
    identity: object = None
    notified: object = None
    initialized: bool = False
    message: str = ""
    started: float | None = None
    timeline: tuple = ()

    @classmethod
    def compile(cls, shortcut):
        # Compile cumulative offsets once. No timers or threads survive a configuration change.
        delay = 0
        timeline = []
        for step in shortcut["steps"]:
            if step["action"] == "wait":
                delay += step["seconds"]
            else:
                timeline.append((delay, step["action"], step.get("target", ""), step.get("seconds", 5)))
        return cls(timeline=tuple(timeline))

    def event(self, rule, value, now):
        # A retained snapshot on subscription is not a new notification. Use a sequence ID
        # so a retry is harmless and two notifications with identical text are distinct.
        event = value if isinstance(value, dict) else {"id": value}
        token = event.get("id")
        if type(token) in (int, str) and token != self.notified:
            self.notified = token
            if self.initialized and (rule["value"] == "*" or rule["value"] == event.get("source")):
                self.started = now
                text = event.get("text")
                self.message = text[:100] if isinstance(text, str) and text.isprintable() else ""
        self.initialized = True

    def step(self, rule, identity, now, origin):
        if identity != self.identity:
            self.identity, self.since = identity, now if origin is None or identity is None else origin
        if identity is None:
            if now - self.since >= rule["exit"]:
                self.started = None
                if rule["op"] != "soon":
                    self.notified = None
        elif now - self.since >= rule["enter"]:
            if identity != self.notified:
                self.started = now if origin is None else self.since + rule["enter"]
                self.notified = identity

    def outputs(self, rule, value, now, wall_ms, origin=None):
        event = rule["op"] == "event"
        if event:
            self.event(rule, value, now)
        else:
            self.step(rule, match(rule, value, wall_ms), now, origin)
        if self.started is None:
            return {}
        result = {}
        for delay, effect, target, seconds in self.timeline:
            start = self.started + delay
            if start > now:
                break
            if (event or effect == "banner") and now >= start + seconds:
                result.pop(_channel(effect), None)
                continue
            if effect == "banner":
                target = target.replace("{text}", self.message or "收到新通知")[:100]
            channel = _channel(effect)
            result[channel] = (effect, target) if channel == "display" else target
        if event and not result and now >= self.started + self.timeline[-1][0]:
            self.started, self.message = None, ""
        return result


class Rules:
    """One render session. Resolve bindings on config or provider changes, never scan files per frame."""

    def __init__(self, engine):
        self.engine = engine
        self.config = None
        self.bindings = []
        self.topics = set()
        self.cooldown_until = 0
        self.next_sample = 0
        self.effects = {}

    def configure(self, config, enabled, locked=False):
        bindings = []
        watchers = set()
        for item in config["shortcuts"]:
            if not enabled or not item["enabled"]:
                continue
            r = item["trigger"]
            if locked and not (r["source"] == "builtin" and r["contract"] == "desktop.session@1"
                               and r["field"] in ("inactive", "locked", "display_off")):
                continue
            bindings.append((item, resolve_signal(self.engine, r, watchers)))
        self.engine.companions.watch(watchers)
        if self.config == config and bindings == [(r, s) for r, s, _ in self.bindings]:
            return
        self.config = config
        self.bindings = [(item, s, Edge.compile(item)) for item, s in bindings]
        self.topics = {s.topic for _, s, _ in self.bindings if s and not s.frame}
        self.effects = {}
        self.next_sample = 0

    def activity(self, now):
        if self.bindings:
            self.cooldown_until = now + self.engine.settings.automation["cooldown"]
        self.next_sample = 0

    def sample(self, now, frames):
        if not self.bindings or now < self.next_sample:
            return self.effects
        self.next_sample = now + .2
        wall_ms = time.time() * 1000
        effects, snapshots = {}, {}
        idle_display = None
        for item, signal, edge in self.bindings:
            rule = item["trigger"]
            if not signal:
                continue
            if signal.topic not in snapshots:
                if signal.frame:
                    value = frames.get(signal.topic)
                else:
                    env = self.engine.feeds.get(signal.topic)
                    value = env["value"] if env["state"] == "ready" else None
                snapshots[signal.topic] = value if isinstance(value, dict) else {}
            data = snapshots[signal.topic]
            value = data.get(rule["field"])
            session = signal.topic == "desktop.session@1"
            idle = session and rule["field"] in ("idle", "idle_quiet")
            origin = None
            if idle and rule["op"] == "gte" and value is not None:
                origin = now - value + float(rule["value"])
            elif session and value is True:
                origin = data.get("since", {}).get(rule["field"])
            for channel, output in edge.outputs(rule, value, now, wall_ms, origin).items():
                if channel == "display" and idle:
                    idle_display = idle_display or output
                elif channel == "banner" or session or now >= self.cooldown_until:
                    effects.setdefault(channel, output)
        if idle_display and "hold" not in effects and "display" not in effects:
            effects["display"] = idle_display
            if idle_display[0] == "off":
                effects["idle_off"] = True
        self.effects = effects
        return effects


@lru_cache(maxsize=1)
def _font():
    for path in (Path("/System/Library/Fonts/PingFang.ttc"),
                 Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
                 *sorted((library.ROOT / "design/vendor").glob("*.ttf"))):
        try:
            return ImageFont.truetype(str(path), 18)
        except OSError:
            pass
    return ImageFont.load_default(18)


def banner(image, text):
    frame = image.copy()
    frame.info.pop("neos_media_key", None)
    strip = frame.crop((0, 0, 480, 48))
    draw = ImageDraw.Draw(strip)
    draw.rounded_rectangle((8, 4, 471, 43), 19, fill="#151921", outline="#755831")
    draw.ellipse((23, 20, 31, 28), fill="#ffc264")
    font = _font()
    label = text
    while text and draw.textlength(label, font) > 408:
        text = text[:-1]
        label = text + "…"
    draw.text((44, 23), label, anchor="lm", fill="white", font=font)
    frame.paste(strip, (0, 0))
    return frame
