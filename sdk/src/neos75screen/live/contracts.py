"""Versioned screen contracts. Transport and installation are independent of the contract ID."""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import library

_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}(?:\.[a-z][a-z0-9_-]{0,31}){1,3}@[1-9][0-9]{0,3}")


@dataclass(frozen=True)
class Contract:
    id: str
    title: str
    topic: str
    fields: str
    transport: str = "feed"
    strategy: str = "single"
    replaceable: bool = False
    parameter: str | None = None
    desktop_control: bool = False

    @property
    def host_only(self):
        return self.transport == "native"

    def source_topic(self, subscriptions, options):
        from .feeds import resolve_subscription_spec
        if self.topic in subscriptions:
            return subscriptions[self.topic][0]
        if self.parameter:
            spec = self.topic + ":{" + self.parameter + "}"
            return resolve_subscription_spec(spec, options)[1]
        return self.topic

    @property
    def alias(self):
        return self.id.split("@")[0]


# The frame and native transports keep large bitmaps and audio samples off the JSON service bus.
BUILTINS = {c.id: c for c in (
    Contract("clock.time@1", "本地时间", "clock", "now", "frame"),
    Contract("keyboard.status@1", "键盘状态", "keyboard", "kb_battery kb_charging kb_link", "frame"),
    Contract("system.stats@1", "系统监控", "system", "cpu mem gpu disk net net_up temp gpu_temp_c soc_temp_c temp_source thermal_state", "frame"),
    Contract("network.traffic@1", "网络流量", "traffic", "down up unit history", "system"),
    Contract("media.now-playing@1", "正在播放", "media", "title artist album pos dur playing has_media app source", "frame"),
    Contract("media.artwork@1", "歌曲封面", "artwork", "artwork artwork_id artwork_color", "frame", "fallback", True),
    Contract("audio.spectrum@1", "音频频谱", "spectrum", "spec lvl_l lvl_r", "frame"),
    Contract("keyboard.layout@1", "按键布局", "keymap", "layers macros volumeTurn screenTurn", "system"),
    Contract("audio.endpoint@1", "音频设备", "audio", "output muted volume"),
    Contract("media.lyrics@1", "同步歌词", "lyrics", "lines title artist", strategy="fallback", replaceable=True),
    Contract("media.history@1", "播放历史", "media_history", "items"),
    Contract("typing.stats@1", "打字统计", "typing", "wpm peak count streak_s"),
    Contract("calendar.events@1", "日程日历", "calendar", "items days source", strategy="aggregate", replaceable=True),
    Contract("weather.forecast@1", "天气", "weather", "city condition temp hours", strategy="instance", replaceable=True, parameter="city"),
    Contract("focus.timer@1", "专注计时", "timer", "phase remaining_ms"),
    Contract("page.state@1", "页面状态", "state", "namespace data", strategy="instance", parameter="namespace"),
    Contract("radio.playback@1", "网络电台", "radio", "playing station", desktop_control=True),
    Contract("screen.pip@1", "画中画投屏", "pip", "armed mode fit", "native", desktop_control=True),
    Contract("agent.progress@1", "任务与额度", "agent", "source project state title progress windows", "push", "instance", parameter="channel"),
    Contract("status.presence@1", "在线状态", "status", "mode sub", "push", "instance", parameter="channel"),
    Contract("custom.data@1", "自定义数据", "custom", "", "push", "instance", parameter="channel"),
)}
TOPICS = {c.topic: c for c in BUILTINS.values()}
DESKTOP_CONTROLS = {c.topic: c for c in BUILTINS.values() if c.desktop_control}


def validate(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("能力标识应包含命名空间和主版本，例如 home.climate@1")
    return value


def ids(obj, field):
    values = obj.get(field, [])
    if not isinstance(values, list) or len(values) > 16:
        raise ValueError(f"{field} 需要数组，最多 16 项")
    parsed = [validate(item) for item in values]
    if len(set(parsed)) != len(parsed):
        raise ValueError("能力声明重复")
    return parsed


def declarations(path):
    attrs = library.page_attributes(path)
    return {key: attrs.get("data-" + key, "").split() for key in ("requires", "optional")}


def uses(path, contract):
    from .feeds import is_builtin_page
    return is_builtin_page(path) and any(contract in keys for keys in declarations(path).values())


def register_providers(engine):
    """Trusted factories only. An installed manifest can never name a host module or class."""
    from .audio_endpoint import AudioEndpointProvider
    from .calendar_provider import CalendarProvider
    from .lyrics_provider import LyricsProvider
    from .media_history_provider import MediaHistoryProvider
    from .pip_provider import PipProvider
    from .radio_provider import RadioProvider
    from .state_provider import StateStoreProvider
    from .timer_provider import TimerProvider
    from .typing_provider import TypingProvider
    from .weather_provider import WeatherProvider

    factories = (WeatherProvider, CalendarProvider, AudioEndpointProvider, LyricsProvider,
                 MediaHistoryProvider, TypingProvider, RadioProvider, PipProvider, StateStoreProvider, TimerProvider)
    for factory in factories:
        topic = factory.name
        try:
            contract = TOPICS[topic]
            persistent = topic in ("radio", "timer", "state")
            options = {}
            if contract.desktop_control:
                options["on_change"] = lambda payload, key=topic: engine.bus.publish(key, payload)
            if topic == "timer":
                options["on_status_link"] = engine._on_timer_status_link
            if topic in ("timer", "state"):
                options["cycle_scoped"] = True
            provider = factory(engine.feeds, cache_root=engine.state_dir if persistent else engine.capabilities.cache_root,
                               log=engine.log, **options)
            engine.capabilities.register(provider)
        except Exception as exc:  # one broken provider must not disable the others
            engine.log(f"capability {topic} init failed: {exc!r}")


class FrameProviders:
    """Runner-scoped providers. Keep frame clocks, standby and the old top-level DATA ABI."""
    def __init__(self, media, system, spectrum, external, hub):
        self.media = media()
        if external is not None:
            self.media.external = external
        options = {}
        if hub is not None and hasattr(system, "_step_network"):
            options["on_traffic"] = lambda value: hub.publish_system("traffic", value)
        self.system = system(**options).start()
        try:
            self.media.start()
        except Exception:
            self.system.stop()
            raise
        self.spectrum_factory = spectrum
        self.spectrum = None

    def demand_spectrum(self, active, retry):
        if self.spectrum and (not active or (retry and self.spectrum.status.get("state") == "permission_denied")):
            self.spectrum.stop()
            self.spectrum = None
        if active and self.spectrum is None:
            self.spectrum = self.spectrum_factory().start()
        return self.spectrum

    def close(self):
        for provider in (self.system, self.media, self.spectrum):
            if provider is not None:
                provider.stop()


def combine(alias, primary, fallback):
    """Merge only authorized feeds. Never fall back to a source that the page cannot read."""
    value = primary.get("value")
    if primary.get("state") != "ready" or not isinstance(value, dict):
        return fallback
    if alias in ("lyrics", "media.lyrics"):
        return primary if isinstance(value.get("lines"), list) and value["lines"] else fallback
    if alias not in ("calendar", "calendar.events"):
        return primary
    items, days = {}, set()
    for cal in (fallback.get("value"), value):
        if not isinstance(cal, dict):
            continue
        if isinstance(cal.get("days"), list):
            days.update(day for day in cal["days"] if isinstance(day, str))
        if isinstance(cal.get("items"), list):
            for row in cal["items"]:
                if isinstance(row, dict) and type(row.get("start")) is int and isinstance(row.get("title"), str):
                    items[row["start"], row["title"]] = row
    return {**primary, "value": {"source": "combined", "days": sorted(days),
                                "items": [items[key] for key in sorted(items)[:64]]}}


def project_frame(payload, data, frames, subscriptions, hub):
    """Adapt frame channels to named contracts while keeping built-in pages on the fast path."""
    external = subscriptions.get("artwork") or subscriptions.get("media.artwork")
    if external and external[0] and external[1] and hub:
        item = hub.get(external[0])
        value = item.get("value")
        image = value.get("artwork") if isinstance(value, dict) else None
        if isinstance(image, str) and image.startswith(("data:image/jpeg;base64,", "data:image/png;base64,")):
            payload.update(artwork=image, artwork_id=f"{external[0]}:{item['rev']}", artwork_color="")
        elif "artwork" in data:
            payload["artwork"] = data["artwork"]
    for alias, contract in frames.items():
        fields = {k: payload.get(k, data.get(k)) for k in contract.fields.split()}
        payload.setdefault("feeds", {})[alias] = {"v": 1, "state": "ready", "value": fields}
