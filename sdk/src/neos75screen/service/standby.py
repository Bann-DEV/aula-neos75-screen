"""Screen-only standby. No timers outlive a screen session or own the physical knob position."""
from __future__ import annotations

import contextlib
import io
import threading
import time
from urllib.parse import parse_qs, urlencode

from PIL import Image

from ..live import feeds, library, render
from . import automation
from .display_events import watch_displays


ANIMATIONS = ("aquarium", "rain")


def safe_animation(entry):
    """A locked screen may run only built-in animations, with known visual options."""
    name, _, query = entry.partition("?")
    scene = name.removeprefix("neos_")
    if scene not in ANIMATIONS or name != "neos_" + scene:
        return None, ""
    options = parse_qs(query)
    choices = {"water": ("coral", "blue", "jade", "amber"), "ink": ("green", "ice", "amber"),
               "clock": ("1", "0")}
    return scene, urlencode({k: options[k][0] for k, allowed in choices.items()
                             if k in options and options[k][0] in allowed})


class Session:
    """Read-only trigger values and their monotonic origins, independent of any shortcut."""

    def __init__(self, now):
        self.locked = self.display_off = self.playing = False
        self.dismissed = self.idle_off = False
        self.seconds = 0
        self.last_input = self.last_media = now
        self.since = {}

    def update(self, now, *, locked=None, display_off=None, seconds=None, playing=None):
        if locked is not None and locked != self.locked:
            self.locked = locked
            self.last_input = now
            self.idle_off = False
        if display_off is not None:
            self.display_off = display_off
            if not display_off:
                self.dismissed = False
        if seconds is not None:
            if seconds < self.seconds or seconds == 0:
                self.idle_off = False
            self.seconds = seconds
        if playing is not None:
            if self.playing and not playing and not self.idle_off:
                self.last_media = now
            self.playing = playing
        for field, active in (("locked", self.locked), ("display_off", self.display_off),
                              ("inactive", self.locked or self.display_off)):
            if active:
                self.since.setdefault(field, now)
            else:
                self.since.pop(field, None)

    def activity(self, now):
        self.last_input = now
        self.idle_off = False
        if self.display_off and not self.locked:
            self.dismissed = True

    def snapshot(self, now):
        idle = min(self.seconds, now - self.last_input)
        quiet = 0 if self.playing and not self.idle_off else min(idle, now - self.last_media)
        display = self.display_off and not self.dismissed
        return {"locked": self.locked, "display_off": display, "inactive": self.locked or display,
                "idle": idle, "idle_quiet": quiet, "since": self.since}


class Inputs:
    """One generation of read-only state subscriptions. No HID operations on callback threads."""

    def __init__(self, owner, info, watched):
        self.owner = owner
        self.stopped = threading.Event()
        self.info = info
        self.idle = bool(watched & {"idle", "idle_quiet"})
        self.display = bool(watched & {"display_off", "inactive"})

    def start(self):
        threading.Thread(target=self._session, daemon=True, name="standby-session").start()
        if self.display:
            threading.Thread(target=self._display, daemon=True, name="standby-display").start()

    def _session(self):
        while not self.stopped.is_set():
            try:
                browser = render.ElectronBridgeBrowser(self.info)
                for msg in browser.session_events(self.idle, self.stopped):
                    if msg["locked"] is None:
                        self.owner.unavailable(self, "session", "正在确认电脑锁定状态")
                        continue
                    self.owner.signal(self, locked=msg["locked"], seconds=msg["seconds"])
                if not self.stopped.is_set():
                    self.owner.unavailable(self, "session", "桌面会话已断开")
            except Exception as exc:  # a restarting desktop may replace its bridge
                if not self.stopped.is_set():
                    self.owner.unavailable(self, "session", exc)
            if self.stopped.wait(2):
                return

    def _display(self):
        while not self.stopped.is_set():
            try:
                watch_displays(self.stopped, lambda off: self.owner.signal(self, display_off=off))
            except Exception as exc:
                if not self.stopped.is_set():
                    self.owner.unavailable(self, "display", exc)
            if self.stopped.wait(10):
                return


class Standby:
    """Owned by a single ServiceRunner. Only its render thread touches the temporary page."""

    def __init__(self, engine, runner):
        self.engine, self.runner = engine, runner
        self.lock = threading.RLock()
        self.policy = Session(time.monotonic())
        self.animation_query = ""
        self.inputs = None
        self.source_key = None
        self.watched = set()
        self.errors = set()
        self.ready = False
        self.stage = None
        self.saved = None
        self.page = self.own_browser = None
        self.frame_time = 0
        self.epoch = 0
        self.scrubbed = None
        self.dirty = False
        self.black = None
        self.light_retry = 0
        self.status = {"state": "disabled"}
        self.rules = automation.Rules(engine)
        self.temporary = None
        self.banner = self.presence = None
        self._lookup = None
        self._binding = None
        self._notice = None
        self._sequence = 0
        self._settings_ref = None
        self._subscriptions_changed = False

    def notify(self, source, text):
        with self.lock:
            if (not self.ready or self.protected or self.runner._hidden or
                    not any(s and s.topic == "desktop.notification@1" and r["trigger"]["value"] in ("*", source)
                            for r, s, _ in self.rules.bindings)):
                return False
            self._sequence += 1
            self._notice = {"id": self._sequence, "source": source, "text": text}
            self.rules.next_sample = 0
            self.runner._wake.set()
            return True

    def invalidate(self):
        self._binding = self._lookup = None

    def subscriptions_changed(self):
        changed, self._subscriptions_changed = self._subscriptions_changed, False
        return changed

    def signal(self, source, **changes):
        with self.lock:
            if source is not self.inputs:
                return
            p = self.policy
            now = time.monotonic()
            was_ready = self.ready
            was_locked = p.locked
            if "display_off" in changes:
                self.errors.discard("display")
            if "locked" in changes:
                self.errors.discard("session")
                self.ready = True
            p.update(now, **changes)
            if not p.locked:
                self.scrubbed = None
            self.rules.next_sample = 0
            if self.watched or p.locked != was_locked or self.dirty or was_ready != self.ready:
                self.runner._wake.set()

    def unavailable(self, source, kind, exc):
        with self.lock:
            if source is not self.inputs or kind in self.errors:
                return
            self.errors.add(kind)
            self.engine.log(f"屏保联动 {kind}: {exc}")
            if kind == "session":
                self.ready = False
                self.policy.seconds = 0
                self.policy.idle_off = False
            else:
                self.policy.update(time.monotonic(), display_off=False)
            self.runner._wake.set()

    def activity(self, manual=False):
        with self.lock:
            if manual:
                self.saved = None
            now = time.monotonic()
            self.policy.activity(now)
            self.rules.activity(now)
            if self.stage or self.presence:
                self.runner._wake.set()

    def left_slot(self):
        with self.lock:
            self.saved = None  # the firmware restored stock brightness
            self.engine._backlight_forget("standby")
            self.scrubbed = None

    def _configure(self, now, options):
        automate = options["enabled"]
        if options is not self._settings_ref:
            self._settings_ref = options
            triggers = (item["trigger"] for item in options["shortcuts"] if automate and item["enabled"])
            self.watched = {r["field"] for r in triggers if r["source"] == "builtin"
                            and r["contract"] == "desktop.session@1"}
        key = (render.generation(), automate, self.watched)
        if self.source_key == key:
            return
        if self.inputs:
            self.inputs.stopped.set()
        self.source_key = key
        self.inputs = None
        self.errors.clear()
        self.ready = False
        self.policy = Session(now)
        self.scrubbed = None
        if automate:
            info = render.bridge_info()
            if info:
                self.inputs = Inputs(self, info, self.watched)
                self.inputs.start()
            else:
                self.errors.add("session")
        self.dirty = True

    def _close_page(self):
        for obj in (self.page, self.own_browser):
            if obj is not None:
                with contextlib.suppress(Exception):
                    obj.close()
        self.page = self.own_browser = None
        self.frame_time = 0

    def _switch_light(self, dark):
        # Backlight arbitration lives in the engine: standby and wired sleep each claim dark,
        # and the shared base snapshot is restored only when the last claim is released.
        # `saved` stays as this owner's marker (and the base, for status/frame logic).
        if dark:
            if self.saved is not None or not self.runner.screen.capabilities.live_backlight:
                return
            result = self.engine._backlight_claim("standby")
            if result.get("ok"):
                self.saved = dict(result["base"]) if result.get("base") else {"percent": 0, "override": True}
        elif self.saved is not None:
            self.engine._backlight_release("standby")
            self.saved = None

    def _light(self, dark):
        try:
            self._switch_light(dark)
            self.light_retry = 0
            self.errors.discard("brightness")
        except Exception as exc:
            if "brightness" not in self.errors:
                self.engine.log(f"自动背光调节失败：{exc}")
            self.errors.add("brightness")
            self.light_retry = time.monotonic() + 2

    def accepted(self, frame):
        # Re-light only after a new, confirmed frame has replaced the old image.
        with self.lock:
            if not self.valid(frame):
                return False
            if self.saved and self.stage not in ("off", "mask", "manual") and time.monotonic() >= self.light_retry:
                self._light(False)
            return True

    def valid(self, frame):
        tag = frame.info.get("neos_standby")
        if tag != (self.epoch if self.stage else None):
            return False
        if self.protected and (self.temporary or self.stage not in (*ANIMATIONS, "off", "mask", "manual")):
            return False
        return True

    @property
    def protected(self):
        return self.policy.locked or (self.inputs is not None and not self.ready)

    def _publish(self):
        status = {"state": self.stage or ("active" if self.engine.settings.automation["enabled"] else "disabled"),
                  "locked": self.policy.locked, "errors": sorted(self.errors),
                  "page": self.temporary.stem if self.temporary else None, "banner": bool(self.banner),
                  "presence": self.presence}
        if self.status != status:
            self.status = status
            self.engine.bus.publish("standby", status)

    def _page(self, entry, now):
        if not self._lookup or self._lookup[0] != entry or now >= self._lookup[1]:
            self._lookup = (entry, now + 1, automation.resolve_page(entry, self.engine.settings.dirs))
        return self._lookup[2]

    def _decide(self, hidden, now, frames):
        options = self.engine.settings.automation
        available = not hidden and self.ready
        key = (id(options), available, self.protected, id(self.engine.registry.snapshot))
        if key != self._binding or self.dirty:
            self._binding = key
            previous = self.rules.topics
            self.rules.configure(options, available and options["enabled"], self.protected)
            self._subscriptions_changed |= self.rules.topics != previous
        p = self.policy
        frames["desktop.session@1"] = p.snapshot(now)
        frames["desktop.notification@1"] = {"event": self._notice}
        effects = self.rules.sample(now, frames)
        self._notice = None
        if hidden:
            self.saved = None
            p.last_input = now
            return None, None, None, None
        if (options["enabled"] and self.saved is None and (self.engine.backlight or {}).get("percent") == 0
                and not self.engine.backlight_claimed_by("wired_sleep")):
            return "manual", None, None, None
        if not available:
            return ("mask" if self.inputs else None), None, None, None
        stage = page = None
        display = effects.get("display")
        if display:
            effect, target = display
            if effect == "off":
                stage = "off"
                p.idle_off = effects.get("idle_off", False)
            elif effect == "saver" and (animation := safe_animation(target))[0]:
                stage, self.animation_query = animation
            elif self.protected:
                stage = "off"
            else:
                page = self._page(target, now)
                if page:
                    stage = "focus" if effect == "page" else "saver"
                else:
                    self.errors.add("missing")
                    if effect == "saver":
                        stage = "off"
        if self.protected:
            return stage or "mask", None, None, None
        banner = effects.get("banner") if stage in (None, "focus") else None
        return stage, page, banner, effects.get("status")

    def compose(self, frame):
        if self.banner:
            frame = automation.banner(frame, self.banner)
        elif self.temporary:
            frame = frame.copy()
        if self.temporary:
            frame.info["neos_standby"] = self.epoch
        return frame

    def prepare(self, hidden, frames):
        """Called before the HTML and native media branches; the sender thread remains alive."""
        now = time.monotonic()
        options = self.engine.settings.automation
        if not options["enabled"] and self.source_key is None:
            return False
        with self.lock:
            self._configure(now, options)
            self.policy.update(now, playing=bool(frames["media"].get("playing")))
            self.errors.discard("missing")
            previous_query = self.animation_query
            next_stage, page, banner, presence = self._decide(hidden, now, frames)
            changed = (self.dirty or next_stage != self.stage or page != self.temporary
                       or previous_query != self.animation_query)
            self.temporary, self.banner, self.presence = page, banner, presence
            if changed:
                self.dirty = False
                self.light_retry = 0
                self.errors.discard("brightness")
                self.stage = next_stage
                self.epoch += 1
                self.errors.discard("render")
                self.engine._mirror = None
                self.runner.last_frame = None
                self.runner._leave_page()
                self.runner._visit = None
                self.runner._last_frame = self.runner._last_capture = None
                self.runner._force.set()
            if next_stage is not None and self.black is None:
                self.black = Image.new("RGB", (480, 360))
            retry = self.light_retry and now >= self.light_retry
            if next_stage == "off" and (changed or retry):
                self._light(True)
            elif retry and not hidden and self.saved and next_stage not in ("mask", "manual"):
                self.runner._force.set()  # retry restoration only after another acknowledged frame
            self._publish()
        if changed:
            self._close_page()
        return next_stage is not None and page is None

    def _protect_cache(self):
        r = self.runner
        if not r.paged or not r.screen.capabilities.page_cache:
            return
        if not self.protected:
            self.scrubbed = None
            return
        if self.scrubbed == r._cache_epoch:
            return
        out = io.BytesIO()
        self.black.save(out, format="JPEG", quality=65, optimize=True)
        with r._reset_cache():
            for i in range(len(r.pages)):
                if r._hidden or not self.protected:
                    return
                if not r._upload_cache(i, out.getvalue()):
                    return
            self.scrubbed = r._cache_epoch

    def _picture(self, browser, now):
        if self.stage in ("off", "mask", "manual"):
            return self.black.copy()
        if self.page is None:
            if browser is None:
                self.own_browser = browser = render.launch()
            path = library.widgets().get(f"neos_{self.stage}")
            if path is None or not feeds.is_builtin_page(path):
                return self.black.copy()
            self.page = browser.new_page()
            render.open_widget(self.page, library.Widget(path, self.animation_query).url)
        dt = min(150, (now - self.frame_time) * 1000) if self.frame_time else 0
        self.frame_time = now
        render.update_widget(self.page, {"now": time.time() * 1000, "page_label": "",
                                         "frame": {"active": True, "dt_ms": dt, "actions": []}})
        return render.screenshot_image(self.page)

    def draw(self, browser):
        r = self.runner
        now = time.monotonic()
        force = r._force.is_set()
        static = self.stage in ("off", "mask", "manual")
        try:
            if force and self.protected and not static and self.page is None:
                # Don't leave a personal page visible while the browser opens a new tab.
                cover = self.black.copy()
                cover.info["neos_standby"] = self.epoch
                r._sender.post(cover, True, r.index if r.paged else None)
                self._protect_cache()
            if force or not static or r._sender.shown is None:
                r._force.clear()
                frame = self._picture(browser, now)
                frame.info["neos_standby"] = self.epoch
                if r._target is None and not r._hidden and self.valid(frame):
                    r._sender.post(frame, force, r.index if r.paged else None, motion=not force)
            self._protect_cache()
            self.errors.discard("render")
        except Exception as exc:
            if "render" not in self.errors:
                self.engine.log(f"屏保绘制失败：{exc}")
            self.errors.add("render")
            self._close_page()
            r._force.set()
            fallback = self.black.copy()
            fallback.info["neos_standby"] = self.epoch
            r._sender.post(fallback, True, r.index if r.paged else None)
            r._wake.wait(1)
            return
        interval = 1 / (12 if self.stage == "aquarium" else 10) if self.stage in ANIMATIONS else 0.5
        r._wake.wait(max(0, interval - (time.monotonic() - now)))

    def close(self):
        self.engine.companions.watch(set())
        if self.inputs:
            self.inputs.stopped.set()
            self.inputs = None
        self._close_page()
        with self.lock:
            if self.saved and not self.runner.screen.lost and not self.runner._hidden:
                self._light(False)
