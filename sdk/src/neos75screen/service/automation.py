"""Local rules consume declared contract fields. Effects never invoke plugin code or write page slots."""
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
    "desktop.session@1": {"name": "电脑状态", "fields": ["idle", "display_off", "locked"]},
    "desktop.notification@1": {"name": "收到通知", "fields": ["event"]},
}

DEFAULTS = {"enabled": False, "cooldown": 60, "rules": []}
RULE = {"enabled": True, "contract": "", "source": "builtin", "field": "", "op": "eq",
        "value": "", "effect": "page", "target": "", "enter": 2, "exit": 5, "duration": 5}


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


def validate(values, current=None):
    if not isinstance(values, dict) or values.keys() - DEFAULTS.keys():
        raise ValueError("联动设置无效")
    config = {**DEFAULTS, **(current or {}), **values}
    if (type(config["enabled"]) is not bool or not _integer(config["cooldown"])
            or not isinstance(config["rules"], list) or len(config["rules"]) > 32):
        raise ValueError("联动设置无效，最多支持 32 条规则")
    rules = []
    for raw in config["rules"]:
        if not isinstance(raw, dict) or raw.keys() - RULE.keys():
            raise ValueError("联动规则格式无效")
        rule = {**RULE, **raw}
        if (any(type(rule[k]) is not type(v) for k, v in RULE.items())
                or not _integer(rule["enter"]) or not _integer(rule["exit"])
                or not _integer(rule["duration"], 1, 60)):
            raise ValueError("联动选项或时间无效")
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
            if rule["field"] == "locked" and rule["effect"] != "off":
                raise ValueError("锁定时只允许息屏或使用安全屏保")
            if rule["field"] == "event" and rule["op"] != "event":
                raise ValueError("通知需要事件触发")
        target = rule["target"]
        if rule["effect"] in ("page", "saver"):
            check_entry(target)
        elif rule["effect"] == "banner":
            if not target.strip() or not target.isprintable() or len(target) > 100:
                raise ValueError("提醒内容需要 1 至 100 个字符")
        elif rule["effect"] == "status":
            if target not in ("meeting", "focus", "onair", "away"):
                raise ValueError("状态无效")
        elif rule["effect"] not in ("off", "hold") or target:
            raise ValueError("不支持的联动动作")
        rules.append(rule)
    return {**config, "rules": rules}


@dataclass(frozen=True)
class Signal:
    topic: str
    reader: str = ""
    frame: bool = False


def resolve_signal(engine, rule):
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
        if item.id == source and item.running and field in item.fields:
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
    until: float = 0
    identity: object = None
    active: bool = False
    notified: object = None
    initialized: bool = False
    message: str = ""

    def event(self, rule, value, now):
        # A retained snapshot on subscription is not a new notification. Use a sequence ID
        # so a retry is harmless and two notifications with identical text are distinct.
        event = value if isinstance(value, dict) else {"id": value}
        token = event.get("id")
        if type(token) in (int, str) and token != self.notified:
            self.notified = token
            if self.initialized and (rule["value"] == "*" or rule["value"] == event.get("source")):
                self.until = now + rule["duration"]
                text = event.get("text")
                self.message = text[:100] if isinstance(text, str) and text.isprintable() else ""
        self.initialized = True
        if now >= self.until:
            self.message = ""
        return now < self.until

    def step(self, rule, identity, now):
        if identity != self.identity:
            self.identity, self.since = identity, now
        if identity is None:
            if now - self.since >= rule["exit"]:
                self.active = False
                if rule["op"] != "soon":
                    self.notified = None
        elif now - self.since >= rule["enter"]:
            self.active = True
            if identity != self.notified:
                self.notified, self.until = identity, now + rule["duration"]
        return now < self.until if rule["effect"] == "banner" else self.active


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
        rules = [r for r in config["rules"] if enabled and r["enabled"]]
        if locked:
            rules = [r for r in rules if r["source"] == "builtin" and
                     r["contract"] == "desktop.session@1" and r["effect"] == "off"]
        bindings = [(r, resolve_signal(self.engine, r)) for r in rules]
        if self.config == config and bindings == [(r, s) for r, s, _ in self.bindings]:
            return
        self.config = config
        self.bindings = [(r, s, Edge()) for r, s in bindings]
        self.topics = {s.topic for _, s, _ in self.bindings if s and not s.frame}
        self.engine.companions.watch({s.reader for _, s, _ in self.bindings if s and s.reader})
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
        for rule, signal, edge in self.bindings:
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
            if rule["op"] == "event":
                if not edge.event(rule, value, now):
                    continue
            elif not edge.step(rule, match(rule, value, wall_ms), now):
                continue
            effect, target = rule["effect"], rule["target"]
            if effect in ("page", "saver", "off"):
                if now >= self.cooldown_until:
                    effects.setdefault("display", (effect, target))
            elif effect == "banner":
                if "banner" not in effects:
                    effects["banner"] = target.replace("{text}", edge.message or "收到新通知")[:100]
            elif now >= self.cooldown_until:
                effects.setdefault(effect, target)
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
