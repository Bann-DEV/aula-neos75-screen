"""The service's core: owns the screen (real or fake), runs the widget runner on a thread, keeps the status
and publishes events to the API's subscribers.

The screen is opened only while the runner runs, so stopping the runner releases the HID device for other
tools. A missing screen is looked for every few seconds while the runner should run. A screen that goes away
(unplugged, the keyboard reconnected or left wired mode) ends the session at once; when it appears again it has
usually just booted, so it is opened APPEAR_WAIT_S later, after the stock boot animation.
"""
from __future__ import annotations

import collections
import copy
import io
import json
import os
import queue
import sys
import threading
import types
import uuid
import time
from contextlib import nullcontext
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from .. import knobmap, knobpress
from .._windows_usb import screen_driver_mismatch
from ..live import actions as actions_mod, capabilities as capabilities_mod, feeds as feeds_mod, library, render
from ..live import contracts, runner as runner_module
from ..live.platform_mac import helper_path
from ..live._provider_util import read_json_file, write_json_atomic
from ..live.providers import ExternalMedia
from ..live.runner import WidgetRunner
from .companions import Companions
from .provider_runtime import ProviderRuntime
from .registry import Registry
from .standby import Standby
from .wired_sleep import WiredSleep
from . import API_VERSION, catalog
from .paths import Settings, cache_dir, data_dir, pages_file, remaining_reboot_silence, state_dir

RETRY_S = 3.0
APPEAR_WAIT_S = 20.0  # a re-enumerated MCU may still be in its stock boot animation
EARLY_LOSS_S = 10.0
LONG_ABSENCE_S = 60.0
TRIAL_BOOT_WAIT_S = 85.0  # allow for the boot animation and the release firmware's trial period
UNSTABLE_HINT = "屏幕启动后反复断开，已暂停自动重连。请保持供电，待屏幕稳定后再手动开始显示。"
TICK_S = 1.0
LOG_LINES = 300
VERIFY_FRAME_S = 3.0
VERIFY_OBSERVE_S = 10.0


@dataclass
class _DisplayCheck:
    session_id: str
    version: int
    dual: bool
    started: float
    confirmed: int = 0
    dual_confirmed: int = 0
    state: str = "waiting"
    received: float | None = None
    code: str | None = None

    @property
    def active(self) -> bool:
        return self.state in ("waiting", "observing")

    def snapshot(self) -> dict:
        return dict(session_id=self.session_id, version=self.version, state=self.state, code=self.code,
                    dual_active=self.dual, confirmed=self.confirmed, dual_confirmed=self.dual_confirmed,
                    first_ms=None if self.received is None else round((self.received - self.started) * 1000))

    def sample(self, trace: dict, now: float, *, baseline: bool = False) -> None:
        count, dual = trace.get("confirmed"), trace.get("dual_confirmed")
        if (type(count) is not int or type(dual) is not int or not 0 <= dual <= count
                or count < self.confirmed or dual < self.dual_confirmed or (dual and not self.dual)):
            self.code = "INVALID_COUNTERS"
            return
        fresh = count > self.confirmed and (not self.dual or dual > self.dual_confirmed)
        self.confirmed, self.dual_confirmed = count, dual
        if baseline:
            return
        if self.received is not None:
            if now - self.received >= VERIFY_OBSERVE_S:
                self.state = "verified"
        elif now - self.started >= VERIFY_FRAME_S:
            self.code = "FRAME_TIMEOUT"
        elif fresh:
            self.received = now
            self.state = "observing"


class EventBus:
    """Fan-out of events to the API's stream subscribers; a slow subscriber loses old events, never blocks."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, kind: str, data: dict | None = None) -> None:
        event = {"type": kind, "time": time.time(), **(data or {})}
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass

    @property
    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)


class _Stop(Exception):
    """Raised inside the runner's loop to end it (the runner has no stop of its own)."""


class ServiceRunner(WidgetRunner):
    """WidgetRunner with a stop request, extra widget folders and a frame hook (live mirror, frame rate).

    Uses these runner internals: `_config_changed` (called first in every loop pass), `_show`, `_wake`,
    `_config_*`, `_stamp`, `frames`, `regions`, `index`, `pages`, `_keyboard`."""

    def __init__(self, *args, dirs=(), on_update: Callable | None = None, **kwargs) -> None:  # noqa: ANN001, ANN002, ANN003
        self.dirs = list(dirs)
        super().__init__(*args, **kwargs)
        self.stop_requested = threading.Event()
        self.on_update = on_update
        self.updates: collections.deque[float] = collections.deque(maxlen=240)
        self.last_frame = None

    def request_stop(self) -> None:
        self.stop_requested.set()
        self._wake.set()

    def _config_changed(self):  # noqa: ANN202
        if self.stop_requested.is_set():
            raise _Stop
        if self.config is None or time.monotonic() - self._config_at < runner_module.CONFIG_CHECK_S:
            return None
        self._config_at = time.monotonic()
        stamp = self._stamp()
        if stamp == self._config_stamp:
            return None
        self._config_stamp = stamp
        try:
            pages = library.resolve(library.load(self.config), self.dirs)
        except (ValueError, OSError) as exc:
            self.log(f"pages not changed: {exc}")
            return None
        return pages if pages != self.pages else None

    def _show(self, frame, shown):  # noqa: ANN001, ANN202
        if self.standby and not self.standby.valid(frame):
            return None
        before = (self.frames, self.regions)
        canvas = super()._show(frame, shown)
        if canvas is not None and self.standby and not self.standby.accepted(frame):
            return None
        if canvas is not None and (self.frames, self.regions) != before:
            self.updates.append(time.monotonic())
            self.last_frame = canvas
            if self.on_update is not None:
                self.on_update(canvas)
        elif canvas is not None and self.last_frame is None:
            self.last_frame = canvas
        return canvas

    def fps(self, window: float = 3.0) -> float:
        cutoff = time.monotonic() - window
        count = 0
        for t in reversed(self.updates):
            if t < cutoff:
                break
            count += 1
        return round(count / window, 1)


def _load_fake_module():  # noqa: ANN202
    """sdk/tests/fake_device.py: the protocol-level fake screen the SDK's tests use."""
    import importlib.util
    path = library.ROOT / "sdk" / "tests" / "fake_device.py"
    spec = importlib.util.spec_from_file_location("neos75_fake_device", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"fake device not found: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module   # dataclasses look their module up while the file executes
    spec.loader.exec_module(module)
    return module


def fake_keyboard_raw(battery: int | None = None, charging: bool = False, link: int = 4) -> bytes:
    """Keyboard status bytes for the fake screen; battery None: nothing reported (the default, so a demo
    never shows a made-up battery level that could pass for the real keyboard's)."""
    raw = bytearray(26)
    if battery is not None:
        raw[13], raw[14], raw[16] = 2 if charging else 0, battery, link
    return bytes(raw)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok and code.value == 259)
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _flash_lock_active(data_dir: Path) -> bool:
    if remaining_reboot_silence(data_dir) > 0:
        return True
    lock_file = data_dir / "flashing.lock"
    if not lock_file.is_file():
        return False
    try:
        doc = json.loads(lock_file.read_text(encoding="utf-8"))
        pid = int(doc.get("pid") or 0) if isinstance(doc, dict) else 0
    except Exception:  # noqa: BLE001
        return True
    return bool(pid and _pid_alive(pid))


def _classify_runner_error(exc: Exception, *, connected: bool) -> tuple[str, bool]:
    """Classify a runner/screen exception into (machine_code, is_device_fault)."""
    from ..errors import Neos75Error, ProtocolError, StockFirmware, Timeout
    from ..live.cdp import CDPError

    if isinstance(exc, StockFirmware):
        return "STOCK_FIRMWARE", False
    if isinstance(exc, CDPError):
        if "no browser" in str(exc).lower():
            return "BROWSER_MISSING", False
        return "BROWSER_FAILED", False
    if isinstance(exc, Timeout):
        return "SCREEN_TIMEOUT", True
    if isinstance(exc, (ProtocolError, Neos75Error)):
        return "SCREEN_PROTOCOL", True
    if isinstance(exc, (FileNotFoundError, ValueError)):
        return "PAGE_CONFIG", False
    return "UNKNOWN", not connected


class Engine:
    def __init__(self, settings: Settings | None = None, fake: bool = False, config: Path | None = None,
                 settings_path: Path | None = None, previewer=None, log_stdout: bool = True) -> None:  # noqa: ANN001
        self.settings = settings or Settings.load(settings_path)
        self.settings_path = settings_path
        self.fake = fake
        self.config = config or pages_file()
        self.bus = EventBus()
        self.previewer = previewer
        self.started_at = time.time()
        self.log_lines: collections.deque[dict] = collections.deque(maxlen=LOG_LINES)
        self._log_stdout = log_stdout
        self._lock = threading.RLock()
        # The runner thread never takes this lock: lifecycle callers may hold it across join().
        self._lifecycle_lock = threading.RLock()
        self._sleeping = False
        self._suspended_runner = False
        self._last_resume = float("-inf")
        self._upload_lock = threading.Lock()
        self._uploading = False
        self._want_run = False
        self._early_loss_at: float | None = None  # pending retry, including a manual restart
        self._ba_builds: set[tuple[int, str]] = set()  # failed dual transfers followed by a startup disconnect
        self._last_display_trace: dict | None = None
        self._history_lock = threading.Lock()
        self._trace_id: str | None = None
        self._verification: _DisplayCheck | None = None
        self._trace_seen = (False, False)
        self._interrupt = threading.Event()   # set by stop(): ends the waits between connection attempts
        self._thread: threading.Thread | None = None
        self._runner: ServiceRunner | None = None
        self._cycle_lock = threading.RLock()
        self._screen = None
        self._fake_device = None
        self._fake_module = None
        self.external_media = ExternalMedia()
        self.feeds = feeds_mod.FeedHub(on_change=self._on_feed_change)
        self.state_dir = state_dir(self.config.parent, self.log)
        self._transfer_history = self.state_dir / "hid-compatibility.json"
        saved = read_json_file(self._transfer_history, log=self.log)
        self._serial_builds: set[tuple[int, str]] = set()
        if isinstance(saved, list):
            self._serial_builds.update((6, build) for build in saved if isinstance(build, str) and build)
        self.companions = Companions(self.feeds, self.state_dir / "companions.json",
                                     on_change=lambda: self.bus.publish("companions"))
        self.feed_policy = feeds_mod.FeedPolicy(self.settings.feed_grants)
        self.action_router = actions_mod.ActionRouter(
            on_control=self._dispatch_control_action,
            on_page_action=self._dispatch_page_action,
            on_change=self._on_action_router_change,
        )
        self.capabilities = capabilities_mod.ProviderManager(
            self.feeds, cache_root=cache_dir(), log=self.log, cycle_scoped=True
        )
        self.providers = ProviderRuntime(self)
        self.registry = Registry(self)
        self.feed_policy.registry = self.registry
        self._visible_widget = None
        self.capabilities.configure_all(self.settings.capabilities)
        self._sync_cycle_topics()
        if self.previewer is not None and hasattr(self.previewer, "set_sensitive_topics"):
            self.previewer.set_sensitive_topics(self.capabilities.privacy_sensitive_topics())
        self.runner_state = "stopped"      # stopped | starting | running | waiting | stopping | error
        self.runner_error: str | None = None
        self.runner_error_code: str | None = None
        self.device_state = "idle"          # idle | connecting | connected | absent | error
        self.device_error: str | None = None
        self.device_error_code: str | None = None
        self.device_info: dict = {}
        self.backlight: dict[str, Any] | None = None
        self._backlight_claims: dict[str, dict | None] = {}  # owner -> shared base snapshot
        self._backlight_base: dict | None = None
        self._backlight_lock = threading.RLock()
        self.wired_sleep: WiredSleep | None = None
        self._kb_probe: dict = {}
        self._kb_probe_at = float("-inf")
        self._kb_probing = False
        self._suspend_stamp: tuple[float, float, int] | None = None
        self.visible: bool | None = None
        self.host_page: int | None = None
        self.keyboard: dict = {"reported": False, **({"simulated": True} if fake else {})}
        self.run_started: float | None = None
        self._frame_version = 0
        self._mirror: tuple[int, bytes] | None = None
        self._last_tick: dict = {}
        self._selection_stamp = self._stamp()
        self._closed = threading.Event()
        self._ticker = threading.Thread(target=self._tick_loop, name="neos75d-tick", daemon=True)
        self._ticker.start()
        from .keyboard import KeyboardControl
        self.kb = KeyboardControl(self.config.parent, log=self.log)   # the keyboard itself (VIA), not the screen
        if self.fake:                                                 # a simulated keyboard next to the fake screen
            from .. import via
            if self._fake_module is None:
                self._fake_module = _load_fake_module()
            fake_via = self._fake_module.FakeVia()
            self.kb = KeyboardControl(self.config.parent / "fake-keyboard", log=self.log, simulated=True,
                                      opener=lambda: via.Keyboard(fake_via, self.kb.definition, "wired"))

        # The knobs' own actions (knobmap): next to the selection file, independent of the runner (the volume
        # knob and the presses work without the screen; screen-knob turns need the screen in use).
        self.knobs_path = self.config.parent / "knobs.json"
        self.knobs = knobmap.KnobMapper(
            knobmap.load(self.knobs_path),
            set_takeover=self._set_knob_takeover,
            require_takeover=lambda: getattr(self._runner, "skip_stock_pages", False),
            listen_keyboard=not (self.fake and sys.platform == "darwin"),
            via_keys=self.kb.knob_enhance_status()["via_keys"],
            step_page=self._step_page,
            cycle_style=self._cycle_current_style,
            page_input=self._page_input,
            screen_trigger=self._on_screen_trigger,
            trigger_resolver=self.action_router.active_vk_triggers,
            on_trigger=self._on_screen_trigger,
            on_action=self._on_knob_action,
            log=self.log,
        )
        self.knobs.start()
        # Wired sleep: desktop executes the vendor timer while wired (see wired_sleep.py).
        # Independent of the runner; the screen part degrades when realtime display is off.
        screen_port = types.SimpleNamespace(
            claim=lambda: self._backlight_claim("wired_sleep"),
            release=lambda: self._backlight_release("wired_sleep"),
            forget=lambda: self._backlight_forget("wired_sleep"))
        self.wired_sleep = WiredSleep(
            self.kb, screen_port, self.kb.backup_path.with_name("wired_sleep_recovery.json"),
            log=self.log, on_status=lambda st: self.bus.publish("wired_sleep", st))
        self._apply_wired_sleep_setting()
        self.wired_sleep.start()
        self._bind_key_pulse_hook(True)
        self.kb.set_on_summary_change(lambda _snap: self._refresh_keymap_feed())
        self._refresh_keymap_feed()

    def radio_provider(self):  # noqa: ANN201
        return self.capabilities.get("radio")

    def pip_provider(self):  # noqa: ANN201
        return self.capabilities.get("pip")

    def _bind_key_pulse_hook(self, attach: bool) -> None:
        cb = self.capabilities.on_key_pulse if attach else None
        if hasattr(self.knobs, "set_key_pulse_callback"):
            try:
                self.knobs.set_key_pulse_callback(cb)
            except Exception as exc:  # noqa: BLE001
                self.log(f"knobs key pulse hook: {exc}")
        if hasattr(knobpress, "set_key_pulse_callback"):
            try:
                current = knobpress.get_key_pulse_callback() if hasattr(knobpress, "get_key_pulse_callback") else None
                if attach or current in (None, self.capabilities.on_key_pulse):
                    knobpress.set_key_pulse_callback(cb)
            except Exception as exc:  # noqa: BLE001
                self.log(f"knobpress key pulse hook: {exc}")

    # --- wired sleep ---------------------------------------------------------------------------------

    def _apply_wired_sleep_setting(self) -> None:
        ws = self.wired_sleep
        if ws is None:
            return
        enabled = bool(self.settings.wired_sleep_enabled)
        ws.set_enabled(enabled)
        self.knobs.set_activity_listener(ws.note_activity if enabled else None)
        if enabled:
            self._kb_probe_at = float("-inf")  # read connection + item 7 promptly

    def _wired_sleep_activity(self, source: str) -> None:
        if self.wired_sleep is not None:
            self.wired_sleep.note_activity(source)

    def _probe_keyboard_for_sleep(self) -> None:
        """Refresh connection/minutes over VIA when telemetry cannot tell us (runner stopped,
        or item 7 may have changed in Aula Hub). At most every 30 s, in the background."""
        ws = self.wired_sleep
        if ws is None or not ws.needs_probe or self._kb_probing:
            return
        now = time.monotonic()
        telemetry_live = bool(self.keyboard.get("reported") and self.keyboard.get("live"))
        due = now - self._kb_probe_at >= (300 if telemetry_live and ws.minutes is not None else 30)
        if not due:
            return
        self._kb_probing = True
        self._kb_probe_at = now

        def probe() -> None:
            try:
                state = self.kb.wired_sleep_read()
                self._kb_probe = state
                ws.set_minutes(state.get("minutes"))
            except Exception as exc:  # noqa: BLE001 - keyboard absent or Aula Hub holds it
                if self._kb_probe:
                    self.log(f"wired sleep probe: {exc}")
                self._kb_probe = {}
            finally:
                self._kb_probing = False

        threading.Thread(target=probe, name="neos75-wired-sleep-probe", daemon=True).start()

    def _sync_wired_sleep_inputs(self) -> None:
        ws = self.wired_sleep
        if ws is None:
            return
        if self.fake:
            connection = "wired"
        elif self.keyboard.get("reported") and self.keyboard.get("live"):
            connection = self.keyboard.get("connection") or "unknown"
        else:
            connection = self._kb_probe.get("connection") or "unknown"
        ws.set_connection(connection)
        if self.fake:
            ws.set_sensing(True)
        elif not self.knobs.pc_input:
            ws.set_sensing(False, "当前平台不支持活动感知，不执行有线休眠")
        elif self.knobs.activity_sensing_ok:
            ws.set_sensing(True)
        elif self.knobs.hook_error_code == "permission_denied":
            ws.set_sensing(False, "活动感知未授权（输入监控），不执行有线休眠")
        elif self.knobs.hook_error:
            ws.set_sensing(False, f"活动感知不可用：{self.knobs.hook_error}")
        else:
            ws.set_sensing(False, "活动感知未就绪")
        screen = self._screen
        ws.set_screen_available(bool(screen is not None
                                     and getattr(screen.capabilities, "live_backlight", False)))
        self._probe_keyboard_for_sleep()

    def set_keyboard_system(self, item: int, value: int) -> int:
        result = self.kb.set_system(item, value)
        if item == 7 and self.wired_sleep is not None:
            self.wired_sleep.set_minutes(result)
        return result

    def set_keyboard_lighting(self, changes: dict) -> dict:
        if self.wired_sleep is None:
            return self.kb.set_lighting(changes)
        return self.wired_sleep.change_lighting(lambda record: self.kb.set_lighting(changes, sleep_record=record))

    def restore_keyboard_backup(self) -> dict:
        if self.wired_sleep is None:
            return self.kb.restore()
        result = self.wired_sleep.change_lighting(lambda record: self.kb.restore(sleep_record=record))
        self._kb_probe_at = float("-inf")
        return result

    # --- backlight arbitration (standby vs wired sleep) ---------------------------------------------
    # Either owner claiming dark keeps the backlight at 0; the shared base snapshot is restored
    # only when the last claim is released. Manual backlight changes forget all claims.

    def backlight_claimed_by(self, owner: str) -> bool:
        with self._backlight_lock:
            return owner in self._backlight_claims

    def _backlight_claim(self, owner: str) -> dict:
        with self._backlight_lock:
            if owner in self._backlight_claims:
                return {"ok": True, "base": self._backlight_base}
            screen = self._screen
            if screen is None or not getattr(screen.capabilities, "live_backlight", False):
                return {"ok": False, "reason": "小屏未关（实时显示未运行或固件不支持背光）"}
            if owner == "wired_sleep" and self.visible is False:
                return {"ok": False, "reason": "小屏未关（原厂页）"}
            if not self._backlight_claims:
                previous = self.backlight
                if not previous or not previous.get("percent"):
                    return {"ok": False, "reason": "小屏未关（背光状态未知或已手动息屏）"}
                self._backlight_base = dict(previous)
                self._write_backlight(0)
            elif (self.backlight or {}).get("percent") != 0:
                self._write_backlight(0)
            self._backlight_claims[owner] = self._backlight_base
            return {"ok": True, "base": self._backlight_base}

    def _backlight_release(self, owner: str) -> None:
        with self._backlight_lock:
            if owner not in self._backlight_claims:
                return
            # Keep ownership and the base until the hardware acknowledges the write.
            if len(self._backlight_claims) > 1:
                if (self.backlight or {}).get("percent") != 0 and self._screen is not None:
                    self._write_backlight(0)
            elif self._backlight_base is not None and self._screen is not None:
                base = self._backlight_base
                self._write_backlight(base["percent"] if base.get("override") else None)
            self._backlight_forget(owner)

    def _backlight_forget(self, owner: str) -> None:
        """Drop a claim without writing (manual override, screen left the slot, session ended)."""
        with self._backlight_lock:
            self._backlight_claims.pop(owner, None)
            if not self._backlight_claims:
                self._backlight_base = None

    # --- logging / events ----------------------------------------------------------------------------

    def log(self, message: str) -> None:
        line = {"time": time.time(), "message": str(message)}
        self.log_lines.append(line)
        if self._log_stdout:
            print(time.strftime("%H:%M:%S"), message, flush=True)
        self.bus.publish("log", {"message": str(message)})

    def _record_display(self, event: str, screen=None, **fields) -> None:  # noqa: ANN001, ANN003
        """Keep only session milestones. Never include raw HID payloads, pages or exception text."""
        trace = screen.display_trace() if screen is not None and hasattr(screen, "display_trace") else None
        with self._history_lock:
            if event == "sample":
                if not trace or screen is not self._screen or self._trace_id is None:
                    return
                seen = bool(trace.get("confirmed")), bool(trace.get("first_error"))
                if not any(seen) or self._trace_seen == seen:
                    return
                self._trace_seen = seen
                event = "transfer_error" if seen[1] else "first_frame"
            if event == "connected":
                self._trace_id = uuid.uuid4().hex[:16]
                self._trace_seen = (False, False)
            entry = dict(at_ms=int(time.time() * 1000), event=event, session_id=self._trace_id)
            entry.update(fields)  # an interrupted check belongs to the session that just ended
            if trace:
                entry["trace"] = trace
            if event in ("lost", "closed"):
                if trace:
                    self._last_display_trace = trace
                self._trace_id = None
            # Logging must not block release of the HID handle when storage is unavailable.
            history = self.config.parent / "screen-history.jsonl"
            try:
                if history.is_file() and history.stat().st_size > 128 * 1024:
                    rows = history.read_bytes().splitlines()[-96:]
                    tmp = history.with_suffix(".tmp")
                    tmp.write_bytes(b"\n".join(rows) + b"\n")
                    tmp.replace(history)
                with history.open("a", encoding="utf-8", newline="\n") as file:
                    file.write(json.dumps(entry, separators=(",", ":")) + "\n")
            except OSError:
                pass
        # "running" precedes the first frame. Refresh only at milestones, even on static pages.
        if event in ("first_frame", "transfer_error"):
            self.bus.publish("display_trace", {"session_id": entry["session_id"], "event": event})

    def _display_problem(self, session_id: str, trace: dict) -> str | None:
        if (not session_id or session_id != self._trace_id or self._screen is None or self._runner is None
                or self.runner_state != "running" or self.device_state != "connected" or not self._want_run):
            return "SESSION_ENDED"
        if (self.runner_error or self.runner_error_code or self.device_error or self.device_error_code
                or trace.get("first_error") or self._screen.dual_hid_error):
            return "TRANSFER_ERROR"
        return None

    def verify_display(self, session_id: str) -> dict:
        """Check a running display without stopping it or probing USB again."""
        with self._lock:
            screen = self._screen
            trace = screen.display_trace() if screen else {}
            caps = self.device_info.get("capabilities", {})
            if (self._uploading or self._sleeping or self.fake
                    or any(_flash_lock_active(d) for d in {data_dir(), self.config.parent})):
                raise RuntimeError("当前无法快速验证，请稍后再试。")
            if (self._display_problem(session_id, trace) or not self.device_info.get("realtime")
                    or not self.device_info.get("build") or caps.get("proto_version") != 2
                    or not caps.get("patch_version") or (screen.dual_hid_active and not caps.get("dual_hid"))):
                raise RuntimeError("屏幕连接或传输状态已变化，请重新检查。")
            if self._verification and self._verification.active:
                return self._verification.snapshot()
            if self.visible is False:
                raise RuntimeError("请先用旋钮切到自定义页面。")
            now = time.monotonic()
            check = _DisplayCheck(session_id, caps["patch_version"], screen.dual_hid_active, now)
            check.sample(trace, now, baseline=True)
            if check.code:
                raise RuntimeError("画面确认计数异常，请重新检查。")
            self._verification = check
            self._runner.request_repaint()
            self.bus.publish("display_verification", check.snapshot())
            return check.snapshot()

    def _update_verification(self) -> None:
        with self._lock:
            check = self._verification
            if not check or not check.active:
                return
            trace = self._screen.display_trace() if self._screen else {}
            now = time.monotonic()
            previous = check.state
            check.code = self._display_problem(check.session_id, trace)
            if not check.code:
                if self._screen.dual_hid_active != check.dual:
                    check.code = "CHANNEL_CHANGED"
                else:
                    check.sample(trace, now)
            if check.code:
                check.state = "failed"
            if previous == check.state:
                return
            data = check.snapshot()
            if not check.active:
                self._record_display("quick_verify", **data, elapsed_ms=round((now - check.started) * 1000),
                                     observed_s=int(now - check.received) if check.received is not None else 0)
            self.bus.publish("display_verification", data)

    # --- selection -----------------------------------------------------------------------------------

    def pages(self) -> list[str]:
        try:
            return library.load(self.config)
        except (ValueError, OSError) as exc:
            self.log(f"selection file unreadable: {exc}")
            return list(library.DEFAULT_PAGES)

    def _resolve_cycle_topics(self, entries: Sequence[str] | None = None) -> set[str]:
        """Resolve all authorized feed/control topics declared by pages currently in the knob cycle."""
        raw_entries = list(entries) if entries is not None else self.pages()
        try:
            widgets = library.resolve(raw_entries, self.settings.dirs)
        except (ValueError, OSError):
            widgets = []
        cycle_size = len(widgets)
        temporary, rules = getattr(self._runner, "subscription_context", (None, ()))
        if temporary and temporary not in widgets:
            widgets.append(temporary)
        # Rules can demand data, but observing a session must never keep it running.
        topics = set(rules).difference(contracts.DESKTOP_CONTROLS, {"timer"})
        services = set()
        cycle_options = {}
        for index, widget in enumerate(widgets):
            info = catalog.describe(widget.stem, widget.path, self.settings.dirs)
            if index < cycle_size and info.get("service", {}).get("runtime") == "python":
                key = info["companion"]
                # Multiple pages bound to the same service have no unambiguous rule target.
                cycle_options[key] = None if key in cycle_options else self._companion_options(widget, info)
            plan = self.registry.resolve(widget)
            services.update(plan.services)
            topics.update(topic for topic, allowed in plan.feeds.values()
                          if topic and allowed and topic not in contracts.DESKTOP_CONTROLS)
            if (native := info.get("native_control")) and feeds_mod.is_builtin_page(widget.path):
                topics.add(native)
            control = self._resolve_control_target(widget, info.get("control"))
            if control and control not in contracts.DESKTOP_CONTROLS and self.feed_policy.is_authorized(widget, control):
                topics.add(control)
        self.companions.set_page_services(services, cycle_options)
        return topics

    def _sync_cycle_topics(
        self,
        entries: Sequence[str] | None = None,
        *,
        publish_events: bool = True,
    ) -> set[str]:
        with self._cycle_lock:
            topics = self._resolve_cycle_topics(entries)
            changed = self.capabilities.sync_cycle_topics(topics)
        if publish_events and changed:
            for name in changed:
                prov = self.capabilities.get(name)
                if prov is not None:
                    self.bus.publish("capability", {"name": name, "capability": prov.status()})
        return topics

    def _on_runner_subscriptions_changed(self, active_keys: set[str]) -> None:
        # Renderer demand can lag a selection edit. It cannot grant itself a lifetime.
        with self._cycle_lock:
            self._sync_cycle_topics()
            self.capabilities.sync_demand(active_keys)

    def set_pages(self, entries: list[str]) -> list[dict]:
        """Validate and save the selection (the runner follows the file within a second)."""
        if not isinstance(entries, list) or not all(isinstance(e, str) and e for e in entries):
            raise ValueError("pages must be a list of widget entries")
        with self._cycle_lock:
            library.save(self.config, entries, self.settings.dirs)
            self._selection_stamp = self._stamp()
            self._sync_cycle_topics(entries)
        selection = self.selection(entries)
        self.bus.publish("selection", {"pages": selection})
        runner = self._runner
        if runner is not None:
            runner._config_at = 0.0
            runner._wake.set()
        return selection

    @property
    def skip_stock_pages(self) -> bool:
        """Use the saved preference for editing offline, but respect a connected older screen."""
        caps = self.device_info.get("capabilities", {})
        return self.settings.skip_stock_pages and not (
            self.device_state == "connected" and caps.get("knob_takeover") is False)

    def page_label(self, index: int) -> str:
        return library.page_label(index, skip_stock_pages=self.skip_stock_pages)

    def selection(self, entries: list[str] | None = None) -> list[dict]:
        return catalog.selection(self.pages() if entries is None else entries, self.settings.dirs,
                                 skip_stock_pages=self.skip_stock_pages)

    def routes_changed(self):
        if self.previewer is not None and hasattr(self.previewer, "set_sensitive_topics"):
            self.previewer.set_sensitive_topics(self.capabilities.privacy_sensitive_topics())
        if self._runner is not None:
            self._runner.pip_provider = self.pip_provider()
        if self._runner is not None:
            self._runner.invalidate_feeds()
        elif self._visible_widget:
            self._on_foreground_change(self._visible_widget, True)
        self._sync_cycle_topics()
        self.bus.publish("plugins")

    def widgets(self) -> list[dict]:
        entries = catalog.widgets(self.settings.dirs)
        for entry in entries:
            widget = library.Widget(Path(entry["path"]))
            deps = self.registry.resolve(widget).dependencies
            if deps:
                entry["dependencies"] = deps
            if owner := self.registry.owner(widget.path):
                entry["plugin"] = owner
        return entries

    def _stamp(self) -> tuple[int, int] | None:
        try:
            st = self.config.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    # --- settings ------------------------------------------------------------------------------------

    def update_settings(self, changes: dict) -> dict:
        if not isinstance(changes, dict):
            raise ValueError("settings must be an object")
        if "capabilities" in changes:
            validated_caps = self.capabilities.validate_configs(changes["capabilities"])
            changes = {**changes, "capabilities": validated_caps}
        updated = Settings(**self.settings.to_dict()).update(changes)
        restart = any(getattr(updated, k) != getattr(self.settings, k)
                      for k in ("interval", "quality", "extra_dirs", "transfer_mode", "skip_stock_pages"))
        grants_changed = updated.feed_grants != self.settings.feed_grants
        caps_changed = updated.capabilities != self.settings.capabilities
        updated.save(self.settings_path)
        self.settings = updated
        if "automation" in changes and self._runner is not None:
            self._runner.request_repaint()
        if grants_changed:
            self.feed_policy.set_grants(updated.feed_grants)
        if caps_changed:
            with self._cycle_lock:
                self.capabilities.configure_all(updated.capabilities)
            if self.previewer is not None and hasattr(self.previewer, "set_sensitive_topics"):
                self.previewer.set_sensitive_topics(self.capabilities.privacy_sensitive_topics())
        if "wired_sleep_enabled" in changes:
            self._apply_wired_sleep_setting()
        if grants_changed or caps_changed or restart:
            self._sync_cycle_topics()
        if grants_changed or caps_changed:
            if self._runner is not None:
                self._runner.invalidate_feeds()
            if self.previewer is not None:
                self.previewer.invalidate()
        if self.previewer is not None:
            self.previewer.dirs = updated.dirs
        self.bus.publish("settings", {"settings": updated.to_dict()})
        if restart and self._want_run:
            self.restart()
        return updated.to_dict()

    # --- runner lifecycle ----------------------------------------------------------------------------

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._sleeping:
                self._suspended_runner = True
                return
            self._start_runner()
            self._suspended_runner = False

    def _start_runner(self, *, recovering: bool = False) -> None:
        if self._uploading:
            raise RuntimeError("正在向键盘 Page 5 写入媒体，请等待完成后再启动实时显示")
        if not self.fake and _flash_lock_active(data_dir()):
            raise RuntimeError("正在刷写屏幕固件或处于 20 秒重启静默保护期，请等待刷写完成后再启动显示")
        with self._lock:
            self._want_run = True
            self._interrupt.clear()
            if self._thread is not None and self._thread.is_alive():
                return
            self._set_runner("starting")
            self._thread = threading.Thread(target=self._run_loop, args=(recovering,), name="neos75d-runner",
                                            daemon=True)
            self._thread.start()

    def stop(self, wait: float = 15.0) -> None:
        with self._lifecycle_lock:
            self._suspended_runner = False
            self._stop_runner(wait)

    def _stop_runner(self, wait: float | None) -> None:
        with self._lock:
            self._want_run = False
            self._interrupt.set()
            runner, thread = self._runner, self._thread
        if runner is not None:
            self._set_runner("stopping")
            runner.request_stop()
        if thread is not None:
            thread.join(wait)
        self._set_runner("stopped")

    def restart(self) -> None:
        with self._lifecycle_lock:
            self.stop()
            self.start()

    def handle_power_event(self, event: str) -> dict:
        if event not in ("suspend", "resume"):
            raise ValueError("event must be suspend or resume")
        with self._lifecycle_lock:
            lock_dirs = {data_dir(), self.config.parent}
            action = "ignored"
            if event == "suspend":
                if any(_flash_lock_active(directory) for directory in lock_dirs):
                    self.log("正在刷写，忽略系统休眠通知")
                elif not self._sleeping:
                    self._suspend_stamp = self.wired_sleep.suspend_stamp() if self.wired_sleep else None
                    self.knobs.reset_state()
                    self._sleeping = True
                    self._last_resume = float("-inf")  # a new sleep cycle, even after a short wake
                    if self._want_run:
                        self._suspended_runner = True
                        self._stop_runner(None)  # release HID before acknowledging suspend
                        self._mirror = None
                        action = "stopped"
            else:
                self._sleeping = False
                if self._suspend_stamp is not None and self.wired_sleep is not None:
                    self.wired_sleep.resume(self._suspend_stamp)
                self._suspend_stamp = None
                now = time.monotonic()
                if now - self._last_resume >= 1.5:
                    self._last_resume = now
                    if any((directory / "flashing.lock").exists() or remaining_reboot_silence(directory) > 0
                           for directory in lock_dirs):
                        self.log("检测到 flashing.lock，跳过唤醒恢复")
                    elif self._suspended_runner:
                        self._start_runner(recovering=True)
                        self._suspended_runner = False
                        action = "started"
            return {"ok": True, "event": event, "action": action}

    def close(self) -> None:
        self.stop()
        if self.wired_sleep is not None:
            self.wired_sleep.shutdown()  # restore lights/screen before exit
            self.knobs.set_activity_listener(None)
        self._bind_key_pulse_hook(False)
        self.capabilities.close()
        self.knobs.stop()
        self._closed.set()
        if self.previewer is not None:
            self.previewer.close()

    def _set_runner(self, state: str, error: str | None = None, error_code: str | None = None) -> None:
        changed = (state, error, error_code) != (self.runner_state, self.runner_error, self.runner_error_code)
        self.runner_state, self.runner_error, self.runner_error_code = state, error, error_code
        if changed:
            self.bus.publish("runner", {"state": state, "error": error, "error_code": error_code})

    def _set_device(self, state: str, error: str | None = None, error_code: str | None = None) -> None:
        changed = (state, error, error_code) != (self.device_state, self.device_error, self.device_error_code)
        self.device_state, self.device_error, self.device_error_code = state, error, error_code
        if changed:
            self.bus.publish("device", {"state": state, "error": error, "error_code": error_code,
                                        "info": self.device_info})

    def _open_screen(self, *, page5: bool = False):  # noqa: ANN202
        from ..screen import Screen
        if not self.fake:
            if page5:
                from ..transport import open_transport
                return Screen.open(open_transport(exclusive_windows=True))
            return Screen.open()
        from ..transport import MockTransport
        if self._fake_module is None:
            self._fake_module = _load_fake_module()
        fake = self._fake_module.FakeScreen(profile="v6", host_pages=True, knob_takeover=True,
                                            keyboard_status=fake_keyboard_raw(), host_timeout_ms=10000)
        transport = MockTransport(fake)
        fake.attach(transport)
        self._fake_device = fake
        return Screen.open(transport)

    def _describe_device(self, screen) -> dict:  # noqa: ANN001
        caps = screen.capabilities
        info = {"fake": self.fake, "realtime": caps.realtime,
                "capabilities": {k: getattr(caps, k, None) for k in
                                 ("proto_version", "patch_version", "flags", "flags2",
                                  "knob", "host_pages", "telemetry", "region", "test_knob", "knob_takeover",
                                  "ext_caps", "direct_fb", "dual_hid", "batch_region", "solid_fill",
                                  "live_backlight", "button_events", "hw_diag",
                                  "max_region_bytes", "cache_pool_bytes", "rx_ring_slots")}}
        if caps.realtime:
            info["capabilities"]["image"] = list(caps.image_size)
        try:
            version = screen.version()
            info["model"], info["build"] = version.model, version.build
        except Exception:  # noqa: BLE001 - the model string is cosmetic
            pass
        try:
            dev_info = screen.info()
            if dev_info.width > 0 and dev_info.height > 0:
                info["page5"] = {
                    "width": int(dev_info.width),
                    "height": int(dev_info.height),
                    "image_space": dev_info.image_space,
                    "gif_space": dev_info.gif_space,
                }
        except Exception:  # noqa: BLE001 - optional stock query
            pass
        return info

    def _wait_for_screen_boot(self) -> bool:
        from ..errors import DeviceNotFound
        from ..transport import screen_present

        # A long absence after a startup loss can include a DFU timeout. Give
        # the newly enumerated screen a quiet trial window before opening HID.
        delay = APPEAR_WAIT_S
        if self._early_loss_at is not None and time.monotonic() - self._early_loss_at >= LONG_ABSENCE_S:
            delay = max(delay, TRIAL_BOOT_WAIT_S)
        self._record_display("enumerated", wait_s=int(delay))
        self.log(f"screen found, connecting in {delay:.0f} s")
        self._set_device("connecting")
        reason = "等待启动稳定" if delay > APPEAR_WAIT_S else "等待开机动画完成"
        self._set_runner("waiting", f"检测到屏幕，{reason}（约 {delay:.0f} 秒）…", "SCREEN_BOOTING")
        if self._early_loss_at is None:
            return not self._interrupt.wait(delay)
        deadline = time.monotonic() + delay
        while (remaining := deadline - time.monotonic()) > 0:
            if self._interrupt.wait(min(RETRY_S, remaining)):
                return False
            if not screen_present():  # enumeration only; a new appearance starts a full wait
                raise DeviceNotFound("screen disappeared during startup")
        return True

    def _run_loop(self, recovering: bool = False) -> None:
        from ..errors import DeviceLost, DeviceNotFound, StockFirmware
        from ..transport import screen_present
        recovering = recovering or self._early_loss_at is not None
        previous_early_loss = False
        unstable = False
        waited_for_boot = False
        last_logged_error: tuple[str, str] | None = None
        # A manual preference can retry a previously failed mode once per runner.
        # Keep the SDK's platform/build restrictions and all live fallback paths.
        mode = self.settings.transfer_mode
        serial_builds = self._serial_builds.copy() if mode == "auto" else set()
        standard_builds = self._ba_builds.copy() if mode == "auto" else set()
        while self._want_run:
            screen = None
            connected = False
            dual_connected_at = None
            try:
                if self.device_state == "idle":
                    self._set_device("connecting")
                if recovering and not self.fake:
                    if not screen_present():
                        waited_for_boot = False
                        raise DeviceNotFound("screen not enumerated")
                    if not waited_for_boot:
                        if not self._wait_for_screen_boot():
                            break
                        waited_for_boot = True
                try:
                    screen = self._open_screen()
                except OSError as exc:
                    raise DeviceNotFound(str(exc)) from exc
                self._screen = screen
                self.device_info = self._describe_device(screen)
                self.backlight = None
                if not screen.realtime:
                    if not self.device_info.get("build"):
                        # HELLO silence alone also occurs while booting. A responsive stock
                        # screen can answer the independent model/version request.
                        raise DeviceNotFound("screen handshake not ready")
                    raise StockFirmware("stock firmware: realtime display unavailable")
                caps = getattr(screen, "capabilities", None)
                dual_capable = getattr(caps, "dual_hid", False)
                if dual_capable:
                    build_key = (caps.patch_version, " ".join(self.device_info.get("build", "").split()))
                    if mode == "standard" or build_key in standard_builds:
                        screen.use_dual_hid = False
                        self.log("已选择常规 HID。" if mode == "standard" else "此前双通道传输失败后屏幕断开，本次使用常规 HID。")
                    elif screen.dual_hid_active:
                        if mode == "serial" or build_key in serial_builds:
                            screen.dual_hid_serialized = True
                        if screen.dual_hid_serialized:
                            self.log("双通道 HID 兼容模式，先发送高速数据，再发送尾包。")
                else:
                    previous_early_loss = False
                self._early_loss_at = None
                if getattr(caps, "live_backlight", False) and getattr(caps, "hw_diag", False):
                    try:
                        d = screen.diag()
                        self.backlight = {
                            "percent": int(d.backlight_percent),
                            "override": bool(d.backlight_override),
                            "stock_percent": int(d.stock_backlight_percent),
                        }
                    except Exception:  # noqa: BLE001 - optional initial backlight snapshot
                        pass
                recovering = waited_for_boot = False
                connected = True
                if dual_capable:
                    dual_connected_at = time.monotonic()
                last_logged_error = None
                self._record_display("connected", screen, build=self.device_info.get("build"),
                                     version=getattr(caps, "patch_version", None),
                                     flags2=getattr(caps, "flags2", None),
                                     dual_active=bool(getattr(screen, "dual_hid_active", False)),
                                     dual_serialized=bool(getattr(screen, "dual_hid_serialized", False)))
                self._set_device("connected")
                self.log(f"screen connected ({'fake' if self.fake else self.device_info.get('model', 'device')})")
                if dual_capable:
                    self.log(f"屏幕构建 {self.device_info.get('build') or '未知'}，补丁 V{caps.patch_version}，"
                             f"双通道启用={getattr(screen, 'dual_hid_active', False)}")
                screen.on_page(self._on_page)
                screen.on_visibility(self._on_visibility)
                screen.on_knob(self._on_knob)
                if hasattr(screen, "on_button"):
                    screen.on_button(self._on_button)
                pages = library.resolve(self.pages(), self.settings.dirs)
                runner = ServiceRunner(pages, screen=screen, interval=self.settings.interval,
                                       skip_stock_pages=self.settings.skip_stock_pages, on_local_page=self._on_page,
                                       quality=self.settings.quality, log=self.log, config=self.config,
                                       dirs=self.settings.dirs, on_update=self._on_update,
                                       external_media=self.external_media,
                                       feeds=self.feeds, feed_policy=self.feed_policy,
                                       on_subscriptions_changed=self._on_runner_subscriptions_changed,
                                       on_media_change=self.capabilities.on_media_track,
                                       on_foreground_change=self._on_foreground_change,
                                       on_state_patch=self._on_state_patch,
                                       pip_provider=self.pip_provider())
                runner.standby = Standby(self, runner)
                if runner.skip_stock_pages:
                    # Remember takeover before the first ENTER even if the mapper worker is busy.
                    screen.set_knob_takeover(True)
                elif self.settings.skip_stock_pages:
                    self.log("屏幕固件不支持旋钮接管，仍会经过原厂页")
                if not self.fake and screen.capabilities.knob and runner.switch_on_press \
                        and not self.knobs.machine.capture().screen_press:
                    try:
                        screen.capture_knob_press()   # as `neos75 widgets`: a press switches pages
                    except OSError:
                        pass
                with self._lock:
                    self._runner = runner
                self.knobs.screen_session()   # a new screen session: send the knob takeover again
                if not self._want_run:
                    break
                self.run_started = time.time()
                self._set_runner("running")
                runner.run(None)
                if not self._want_run:
                    break
                raise RuntimeError("runner ended")
            except _Stop:
                break
            except DeviceLost as exc:
                if not self._want_run:
                    break
                recovering, waited_for_boot = True, False
                last_logged_error = None
                self.device_info = {}
                self._record_display("lost", screen, winerror=getattr(exc.cause, "winerror", None),
                                     kind=type(exc.cause).__name__)
                self.log(f"screen disconnected: {exc.cause}")
                self._set_device("absent", str(exc), "DEVICE_LOST")
                if dual_connected_at is not None:
                    now = time.monotonic()
                    elapsed = now - dual_connected_at
                    if elapsed < EARLY_LOSS_S:
                        self._early_loss_at = now
                        self.log(f"屏幕连接 {elapsed:.2f} 秒后断开，补丁 V{getattr(caps, 'patch_version', '?')}，"
                                 f"双通道启用={getattr(screen, 'dual_hid_active', False)}，"
                                 f"双通道完成帧={getattr(screen, 'dual_hid_frames', 0)}，"
                                 f"双通道错误={getattr(screen, 'dual_hid_error', None) or '无'}")
                        # A new Screen forgets the per-connection fallback. Keep it
                        # for this build across reconnects and manual runner restarts.
                        retry_serial = (getattr(screen, "dual_hid_concurrent_error", None)
                                        and not screen.dual_hid_serialized)
                        if screen.dual_hid_error and not retry_serial:
                            standard_builds.add(build_key)
                            self._ba_builds.add(build_key)
                        if previous_early_loss:
                            unstable = True
                            self.log(UNSTABLE_HINT)
                            break
                        if retry_serial:
                            self.log("并发传输失败，等待屏幕重新启动，重连后使用双通道 HID 兼容模式。")
                        else:
                            self.log("等待屏幕重新启动，重连后使用常规 HID。" if not screen.dual_hid_active
                                     else "等待屏幕重新启动，重连后重新验证显示。")
                    previous_early_loss = elapsed < EARLY_LOSS_S
                self._set_runner("waiting", "键盘屏幕已断开", "DEVICE_LOST")
            except DeviceNotFound as exc:
                recovering = True
                last_logged_error = None
                self.device_info = {}
                booting = "handshake not ready" in str(exc)
                code = "SCREEN_BOOTING" if booting else "DEVICE_ABSENT"
                msg = "屏幕正在启动，等待握手就绪…" if booting else "键盘屏幕未连接"
                driver = screen_driver_mismatch() if not booting and not self.fake else None
                if driver:
                    code = "SCREEN_DRIVER_MISMATCH"
                    msg = f"正常屏幕 5542:0001 使用了 {driver}，请在「屏幕固件」点击「一键救砖」恢复 USB 输入设备驱动。"
                self._set_device("connecting" if booting else "absent", msg if driver else str(exc), code)
                self._set_runner("waiting", msg, code)
            except StockFirmware:
                self._early_loss_at = None
                previous_early_loss = False
                recovering = waited_for_boot = False
                self._set_device("connected")
                err_key = ("STOCK_FIRMWARE", str(self.device_info.get("build", "")))
                if last_logged_error != err_key:
                    last_logged_error = err_key
                    self.log(f"stock firmware detected ({self.device_info.get('model', 'device')} / "
                             f"{self.device_info.get('build', '')}): realtime display unavailable")
                self._set_runner("waiting" if self._want_run else "error",
                                 "当前为原厂固件，尚未解锁实时显示", "STOCK_FIRMWARE")
            except Exception as exc:  # noqa: BLE001 - reported, then retried
                if connected:
                    previous_early_loss = False  # an unrelated page/runner failure broke the sequence
                code, is_device_fault = _classify_runner_error(exc, connected=connected)
                err_key = (code, str(exc))
                if last_logged_error != err_key:
                    last_logged_error = err_key
                    self.log(f"runner error [{code}]: {exc!r}")
                if is_device_fault and self._screen is not None:
                    self._set_device("error", str(exc), code)
                elif connected:
                    self._set_device("connected")
                self._set_runner("waiting" if self._want_run else "error", str(exc), code)
            finally:
                if dual_connected_at is not None and getattr(screen, "dual_hid_concurrent_error", None):
                    serial_builds.add(build_key)
                    if build_key[0] == 6 and build_key[1] and build_key not in self._serial_builds:
                        self._serial_builds.add(build_key)
                        write_json_atomic(self._transfer_history, sorted(b for _, b in self._serial_builds),
                                          log=self.log, label="HID compatibility")
                with self._lock:
                    self._runner = None
                    self._update_verification()
                    self._verification = None
                self._on_foreground_change(None, False)
                self._on_runner_subscriptions_changed(set())
                self.capabilities.on_media_track(None)
                self.visible, self.host_page = None, None
                self.backlight = None
                self._backlight_forget("standby")
                self._backlight_forget("wired_sleep")
                if self.wired_sleep is not None:
                    self.wired_sleep.screen_left_slot()
                    self.wired_sleep.set_screen_available(False)
                if screen is not None and self._trace_id is not None:
                    self._record_display("closed", screen)
                self._screen = None
                self.run_started = None
                if screen is not None:
                    self.knobs.reset_state()
                    try:
                        screen.close()
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"close: {exc}")
                if self._fake_device is not None:
                    self._fake_device.stop()
                    self._fake_device = None
            if self._want_run:
                self._interrupt.wait(RETRY_S)
        self.visible, self.host_page = None, None
        self._set_device("idle")
        if unstable:
            with self._lock:
                if self._want_run:
                    self._want_run = False
                    self._thread = None
                    self._set_runner("error", UNSTABLE_HINT, "SCREEN_UNSTABLE")
                    return
        self._set_runner("stopped")

    # --- screen events (dispatcher thread: keep short) -----------------------------------------------

    def _on_page(self, event) -> None:  # noqa: ANN001
        if self.host_page is not None and event.page != self.host_page:
            self._standby_activity()
        self.host_page = event.page
        self.bus.publish("page", {"index": event.page, "count": event.count,
                                  "label": self.page_label(event.page)})

    def _on_visibility(self, event) -> None:  # noqa: ANN001
        self.visible = bool(event.visible)
        if not self.visible and (standby := getattr(self._runner, "standby", None)):
            standby.left_slot()
        if not self.visible and self.wired_sleep is not None:
            self.wired_sleep.screen_left_slot()
        self.bus.publish("visibility", {"visible": self.visible, "reason": event.reason})
        if not self.visible and self.backlight and self.backlight.get("override"):
            stock_pct = int(self.backlight.get("stock_percent") or self.backlight.get("percent") or 80)
            self.backlight = {"percent": stock_pct, "override": False, "stock_percent": stock_pct}
            self.bus.publish("backlight", dict(self.backlight))

    def _standby_activity(self) -> None:
        if standby := getattr(self._runner, "standby", None):
            standby.activity()

    def _on_knob(self, event) -> None:  # noqa: ANN001
        self._standby_activity()
        self._wired_sleep_activity("knob")
        taken = bool(getattr(event, "taken", False))
        self.bus.publish("knob", {"direction": event.direction, "knob": getattr(event, "knob", "screen"),
                                  "taken": taken})
        if taken and getattr(event, "knob", "screen") == "screen":
            self.knobs.screen_turn(event.direction)

    def _on_button(self, event) -> None:  # noqa: ANN001
        self._standby_activity()
        self._wired_sleep_activity("button")
        taken = bool(getattr(event, "taken", False))
        action_name = getattr(event, "action_name", str(event.action))
        self.bus.publish("button", {
            "button": int(event.button),
            "action": action_name,
            "action_code": int(event.action),
            "raw_code": int(event.raw_code),
            "taken": taken,
        })
        if not taken or not self.visible:
            return
        trigger = {
            (3, 1): "screen:primary",
            (3, 2): "screen:secondary",
            (4, 1): "screen:secondary",
            (5, 1): "screen:up",
            (6, 1): "screen:down",
            (7, 1): "screen:primary",
            (1, 2): "screen:prev",
            (2, 2): "screen:next",
        }.get((int(event.button), int(event.action)))
        if trigger is not None:
            dispatched = self.action_router.dispatch(trigger, knob="button", gesture=f"btn{event.button}_{action_name}")
            if dispatched is not None:
                self._publish_screen_action(dispatched)
                return
        runner = self._runner
        if runner is not None:
            runner.page_input("button", f"btn{event.button}_{action_name}")

    def set_screen_backlight(self, percent: int | None) -> dict[str, Any]:
        """Set RAM-only live PWM backlight (0..100) or restore stock brightness (None). Zero flash writes."""
        def write() -> dict:
            standby = getattr(self._runner, "standby", None)
            with (standby.lock if standby else nullcontext()), self._backlight_lock:
                result = self._write_backlight(percent)
                self._backlight_claims.clear()
                self._backlight_base = None
                if standby:
                    standby.activity(manual=True)
                    standby.runner.request_repaint()
                return result
        return self.wired_sleep.change_backlight(write) if self.wired_sleep else write()

    def _write_backlight(self, percent: int | None) -> dict[str, Any]:
        if percent is not None and (not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100):
            raise ValueError("percent must be an integer 0..100 or null")
        screen = self._screen
        if screen is None:
            raise RuntimeError("键盘屏幕未连接：先开始显示")
        if not getattr(screen.capabilities, "live_backlight", False):
            raise PermissionError("当前屏幕固件不支持无刷写实时背光（需 V5 补丁）")
        status = screen.set_backlight(percent)
        stock_pct = (
            int(self.backlight["stock_percent"])
            if self.backlight and self.backlight.get("stock_percent") is not None
            else (int(status.percent) if not status.override else None)
        )
        if not status.override:
            stock_pct = int(status.percent)
        self.backlight = {
            "percent": int(status.percent),
            "override": bool(status.override),
            **({"stock_percent": stock_pct} if stock_pct is not None else {}),
        }
        res = {"ok": True, **self.backlight}
        self.bus.publish("backlight", dict(self.backlight))
        return res

    def screen_diag(self) -> dict[str, Any]:
        """Read-only v5 hardware diagnostics snapshot (direct FB, backlight, DMA2D ops, flips, ring peaks)."""
        screen = self._screen
        if screen is None:
            raise RuntimeError("键盘屏幕未连接：先开始显示")
        if not getattr(screen.capabilities, "hw_diag", False):
            raise PermissionError("当前屏幕固件不支持硬件诊断（需 V5 补丁）")
        d = screen.diag()
        self.backlight = {
            "percent": int(d.backlight_percent),
            "override": bool(d.backlight_override),
            "stock_percent": int(d.stock_backlight_percent),
        }
        return {
            "direct_fb": d.direct_fb,
            "backlight_override": d.backlight_override,
            "backlight_percent": d.backlight_percent,
            "stock_backlight_percent": d.stock_backlight_percent,
            "overflow_count": d.overflow_count,
            "dma2d_ops": d.dma2d_ops,
            "flips": d.flips,
            "lcd_l0_addr": f"0x{d.lcd_l0_addr:08X}",
            "front_addr": f"0x{d.front_addr:08X}",
            "ring_peak": d.ring_peak,
            "tx_peak": d.tx_peak,
        }

    # --- knob actions (knobmap) ----------------------------------------------------------------------

    def knob_settings(self) -> dict:
        caps = self.device_info.get("capabilities", {}) if self.device_state == "connected" else {}
        return {"config": self.knobs.config, "catalog": knobmap.catalog(),
                "status": {**self.knobs.status(), "connected": self.device_state == "connected",
                           "via_enhanced": self.kb.knob_enhance_status(), "firmware_takeover": caps.get("knob_takeover")}}

    def set_knob_settings(self, config: dict) -> dict:
        saved = knobmap.save(self.knobs_path, config)
        self.knobs.configure(saved)
        self._refresh_keymap_feed()
        self.bus.publish("knobs", {"config": saved})
        return self.knob_settings()

    def enable_knob_enhance(self, *, layer: int = 0, include_press: bool = False) -> dict:
        if not self.fake and (sys.platform != "darwin" or helper_path() is None):
            raise ValueError("启用 VIA 增强模式需要 macOS 和可用的 Neos75Helper 监听旋钮。")
        return self._update_knob_enhance(self.kb.enable_knob_enhance, layer=layer, include_press=include_press)

    def restore_knob_enhance(self, *, force: bool = False) -> dict:
        return self._update_knob_enhance(self.kb.restore_knob_enhance, force=force)

    def _update_knob_enhance(self, change, **options) -> dict:
        with self._lifecycle_lock:
            previous = self.kb.knob_enhance_status()
            try:
                return change(**options)
            finally:
                state = self.kb.knob_enhance_status()
                if state != previous:
                    self.knobs.set_via_enhanced(state["via_keys"])
                    self._refresh_keymap_feed()
                    self.bus.publish("knobs", {"config": self.knobs.config, "via_enhanced": state})

    def _set_knob_takeover(self, on: bool) -> None:
        """Mapper worker thread: switch the firmware's takeover of the screen knob's turns."""
        screen = self._screen
        if screen is None:
            if on:
                raise RuntimeError("键盘屏幕未连接")
            return
        screen.set_knob_takeover(on)

    def _step_page(self, direction: int) -> None:
        """Mapper worker thread: the "screen next/previous page" actions."""
        runner = self._runner
        if runner is not None and runner.skip_stock_pages:
            runner.step_page(direction)
            return
        if self.fake:
            fake = self._fake_device
            if fake is None:
                raise RuntimeError("the fake screen is not running")
            fake.knob(direction, from_host=True)
            return
        screen = self._screen
        if screen is None:
            raise RuntimeError("键盘屏幕未连接")
        screen.inject_knob(direction)

    def _cycle_current_style(self) -> None:
        """Mapper worker thread: cycle the active host page's quick-switch style variant."""
        runner = self._runner
        if runner is None or not self.visible:
            return
        idx = runner.index
        entries = self.pages()
        if not 0 <= idx < len(entries):
            return
        cycled = catalog.cycle_entry_variant(entries[idx], self.settings.dirs)
        if cycled is None:
            return
        new_entry, label = cycled
        if new_entry == entries[idx]:
            return
        entries[idx] = new_entry
        self.set_pages(entries)
        self.log(f"style -> {self.page_label(idx)} {label}")

    def _publish_screen_action(self, dispatched: Mapping[str, Any]) -> None:
        self.bus.publish("screen_action", {
            "action": dispatched["action"],
            "trigger": dispatched.get("trigger"),
            "control": dispatched.get("control"),
        })

    def _page_input(self, knob: str, gesture: str) -> bool:
        fg = self.action_router.foreground()
        if fg["active"] and fg["control"]:
            fallback = {
                "press": "screen:primary", "cw": "screen:next", "hold_cw": "screen:next",
                "ccw": "screen:prev", "hold_ccw": "screen:prev",
            }.get(gesture)
            if fallback is not None and (dispatched := self.action_router.dispatch(fallback, knob=knob, gesture=gesture)) is not None:
                self._publish_screen_action(dispatched)
                return True
        runner = self._runner
        return bool(self.visible and runner is not None and runner.page_input(knob, gesture))

    @staticmethod
    def _resolve_control_target(widget: library.Widget, raw_control: str | None) -> str | None:
        if not isinstance(raw_control, str) or not raw_control.strip():
            return None
        token = raw_control.strip()
        if "{" in token and "}" in token:
            opts = dict(parse_qsl(widget.query, keep_blank_values=True))
            resolved = feeds_mod.resolve_subscription_spec(token, opts)
            if resolved is None:
                return None
            return resolved[1]
        return token.lower()

    @staticmethod
    def _companion_options(widget, info):
        opts = dict(parse_qsl(widget.query, keep_blank_values=True))
        return {opt["key"]: opts.get(opt["key"], catalog._option_default(opt))
                for opt in info.get("options", ()) if opt.get("key")}

    def _on_foreground_change(self, widget: library.Widget | None, active: bool) -> None:
        current = widget if active else None
        self._visible_widget = current
        plan = self.registry.resolve(current) if current else None
        info = catalog.describe(current.stem, current.path, self.settings.dirs) if current else {}
        companion = info.get("companion")
        opts = self._companion_options(current, info) if current and companion else {}
        self.companions.foreground(companion, opts, current.stem if current and companion else None,
                                   readers=plan.readers if plan else ())
        builtin = current and feeds_mod.is_builtin_page(current.path)
        for topic in contracts.DESKTOP_CONTROLS:
            provider = self.capabilities.get(topic)
            if provider:
                provider.set_foreground(bool(builtin and info.get("native_control") == topic))
        if widget is None or not active:
            self.action_router.set_foreground([], control=None, active=False)
            return
        page_actions = info.get("actions") or []
        control = self._resolve_control_target(widget, info.get("control"))
        if control and control.split(":")[0] == "companion":
            control = f"companion:{companion}" if companion and control == "companion" else None
        elif control and control.partition(":")[0] in contracts.DESKTOP_CONTROLS and not builtin:
            control = None
        self.action_router.set_foreground(page_actions, control=control, active=True)
        if control:
            prov_name = control.split(":", 1)[0]
            prov = self.capabilities.get(prov_name)
            if prov is not None and prov.enabled:
                effective_opts: dict[str, str] = {}
                for opt in info.get("options") or ():
                    if isinstance(opt, Mapping) and isinstance(opt.get("key"), str) and opt["key"]:
                        effective_opts[opt["key"]] = catalog._option_default(dict(opt))
                if widget.query:
                    effective_opts.update(parse_qsl(widget.query, keep_blank_values=True))
                if effective_opts:
                    try:
                        prov.apply_page_options(effective_opts)
                        self.capabilities.sync_provider_config(prov_name)
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"page options sync ({prov_name}): {exc!r}")

    def _on_action_router_change(self) -> None:
        knobs = getattr(self, "knobs", None)
        if knobs is not None and hasattr(knobs, "sync_triggers"):
            try:
                knobs.sync_triggers()
            except Exception as exc:  # noqa: BLE001
                self.log(f"sync triggers: {exc!r}")

    def _on_timer_status_link(self, payload: dict[str, Any] | None) -> None:
        try:
            if payload is None:
                self.feeds.clear_external("status")
            else:
                self.feeds.push_external("status", payload)
        except feeds_mod.FeedError as exc:
            self.log(f"timer status link: {exc}")

    def _on_screen_trigger(self, trigger_id: str) -> None:
        try:
            dispatched = self.action_router.dispatch(trigger_id)
            if dispatched is not None:
                self._publish_screen_action(dispatched)
        except Exception as exc:  # noqa: BLE001
            self.log(f"screen trigger {trigger_id!r} failed: {exc!r}")

    def _dispatch_control_action(self, control_target: str, action_id: str, meta: dict[str, Any]) -> dict[str, Any]:
        target = (control_target or "").strip().lower()
        params = dict(meta.get("params") or {})
        if target.startswith("companion:"):
            return self.companions.dispatch(target.partition(":")[2], action_id)
        if target.startswith("state:"):
            params["namespace"] = target[len("state:"):]
            return self.invoke_capability("state", action_id, params)
        return self.invoke_capability(target, action_id, params)

    def _dispatch_page_action(self, action_id: str, trigger: str | None, meta: dict[str, Any]) -> dict[str, Any]:
        runner = self._runner
        if runner is None:
            return {"delivered": False}
        event: dict[str, Any] = {"action": action_id}
        if trigger is not None:
            event["trigger"] = trigger
        for key in ("knob", "gesture"):
            if key in meta:
                event[key] = meta[key]
        if "params" in meta:
            event["params"] = copy.deepcopy(meta["params"])
        return {"delivered": runner.push_action(event)}

    def trigger_screen_action(
        self,
        action_or_trigger: str,
        *,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(action_or_trigger, str) or not action_or_trigger.strip():
            raise ValueError("action or trigger must be a non-empty string")
        token = action_or_trigger.strip()
        dispatched = self.action_router.dispatch(token, params=params)
        if dispatched is None:
            fg = self.action_router.foreground()
            return {"ok": True, "dispatched": False, "action": token, "active": fg["active"], "control": fg["control"]}
        self._publish_screen_action(dispatched)
        return dispatched

    def invoke_capability(
        self,
        name: str,
        action: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = self.capabilities.invoke(name, action, params)
        self.bus.publish("capability", {"name": name, "capability": result["capability"]})
        return result

    def _state_provider(self, *, require_enabled: bool = False):
        prov = self.capabilities.get("state")
        if prov is None:
            raise RuntimeError("状态存储能力未注册")
        if require_enabled and not prov.enabled:
            raise ValueError("能力 state 当前未启用")
        return prov

    def widget_state_list(self) -> list[str]:
        return self._state_provider().list_namespaces()

    def widget_state_get(self, namespace: str) -> dict[str, Any]:
        return self._state_provider().get_state(namespace)

    def widget_state_set(self, namespace: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._state_provider(require_enabled=True).set_state(namespace, body)

    def widget_state_patch(self, namespace: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._state_provider(require_enabled=True).patch_state(namespace, body)

    def _on_state_patch(self, namespace: str, patch: dict) -> None:
        provider = self.capabilities.get("state")
        if provider and provider.enabled:
            provider.invoke("patch", {"namespace": namespace, "data": patch}, from_page=True)

    def widget_state_delete(self, namespace: str) -> dict[str, Any]:
        return self._state_provider(require_enabled=True).delete_state(namespace)

    def _on_knob_action(self, info: dict) -> None:
        self._standby_activity()
        self._wired_sleep_activity("knob")
        self.bus.publish("knob_action", info)

    def _on_update(self, frame) -> None:  # noqa: ANN001
        check = self._verification
        if check and check.state == "waiting":
            self._update_verification()
        # A 100 ms gate halves a steady 12 fps stream. Let the mirror coalesce updates while a JPEG loads.
        self._frame_version += 1
        self.bus.publish("frame", {"frame_version": self._frame_version})

    def warm_previews(self) -> int:
        """Render the previews the app shows (the knob pages with their labels, library cards as the first page)
        in the background, so opening the app finds them cached."""
        if self.previewer is None:
            return 0
        items = [(p["entry"], p["label"]) for p in self.selection()]
        first = self.page_label(0)
        items += [(w["name"], first) for w in self.widgets()]
        return self.previewer.warm(items, self.preview_data())

    # --- persistent stock Page 5 media upload --------------------------------------------------------

    def upload_page5_media(self, path: str, *, fit: str = "cover", quality: int = 85,
                           max_frames: int = 256, speed: float = 1.0,
                           max_fps: float | None = None, start_s: float = 0.0,
                           max_duration_s: float | None = 15.0,
                           zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> dict:
        """Upload an image, animated image (GIF/WebP/APNG/TIFF), SVG or short video persistently to
        stock Page 5 (B0 static or FC multi-frame animation in external SPI NOR flash).

        Stops the live runner first so this upload owns the HID link exclusively, works on both stock
        and patched firmware, publishes `media_upload` progress events, and restores the runner afterward.
        """
        if not self.fake and (_flash_lock_active(data_dir()) or _flash_lock_active(self.config.parent)):
            raise PermissionError("正在刷写屏幕固件或处于重启保护期，请等待完成后再写入 Page 5")
        media_path = Path(path).expanduser()
        if not media_path.is_file():
            raise FileNotFoundError(f"找不到媒体文件：{media_path}")
        if fit not in ("cover", "contain", "stretch"):
            raise ValueError(f"无效的缩放模式：{fit}")
        if not 30 <= int(quality) <= 95:
            raise ValueError("画质必须在 30–95 之间")
        if not 2 <= int(max_frames) <= 256:
            raise ValueError("最大帧数必须在 2–256 之间")
        if not 0 < float(speed) <= 8:
            raise ValueError("播放倍速必须在 0–8 之间")
        if float(start_s) < 0:
            raise ValueError("起始时间不能为负数")
        if max_duration_s is not None and float(max_duration_s) <= 0:
            raise ValueError("最大截取时长必须大于 0")
        if not self._upload_lock.acquire(blocking=False):
            raise PermissionError("已有 Page 5 媒体正在写入，请等待当前任务完成")

        with self._lifecycle_lock:
            self._uploading = True
            was_running = self._want_run
        screen = None
        fake_dev = None
        last_pct = -1

        def publish(state: str, **extra: object) -> None:
            self.bus.publish("media_upload", {"state": state, **extra})

        def on_progress(sent: int, total: int) -> None:
            nonlocal last_pct
            if sent >= total:
                publish("uploading", sent=sent, total=total, percent=99,
                        message="正在等待键盘加载 Page 5，请保持连接…")
                return
            pct = min(98, int(sent * 100 / total))
            if pct != last_pct:
                last_pct = pct
                publish("uploading", sent=sent, total=total, percent=pct,
                        message=f"正在写入键盘 Page 5 闪存… {pct}%")

        try:
            publish("preparing", percent=0, message="正在解码并准备写入 Page 5…")
            if was_running:
                self.stop()
            if (thread := self._thread) is not None and thread.is_alive():
                raise PermissionError("实时显示尚未停止，请稍后再试。")
            screen = self._open_screen(page5=True)
            if self.fake:
                fake_dev = self._fake_device
            self.log(f"Page 5 写入开始：{media_path.name} (fit={fit}, quality={quality}, speed={speed})")
            result = screen.upload_media(
                media_path,
                persistent=True,
                fit=fit,  # type: ignore[arg-type]
                quality=int(quality),
                max_frames=int(max_frames),
                speed=float(speed),
                max_fps=float(max_fps) if max_fps else None,
                start_s=float(start_s),
                max_duration_s=float(max_duration_s) if max_duration_s is not None else None,
                settle_s=0.05 if self.fake else None,
                on_progress=on_progress,
                zoom=float(zoom),
                cx=float(cx),
                cy=float(cy),
            )
            publish("done", percent=100, message="Page 5 传输完成", result=result)
            self.log(f"Page 5 写入完成：{result['mode']} {result['frames']} 帧，{result['bytes']} 字节")
            return {"ok": True, **result}
        except Exception as exc:  # noqa: BLE001
            publish("error", percent=0, message=str(exc), error=str(exc))
            self.log(f"Page 5 写入失败：{exc}")
            raise
        finally:
            if screen is not None:
                try:
                    screen.close()
                except Exception as exc:  # noqa: BLE001
                    self.log(f"close after page5 upload: {exc}")
            if fake_dev is not None:
                fake_dev.stop()
                if self._fake_device is fake_dev:
                    self._fake_device = None
            self._uploading = False
            self._upload_lock.release()
            if was_running and not self._closed.is_set():
                try:
                    self.start()
                except Exception as exc:  # noqa: BLE001
                    self.log(f"resume runner after page5 upload: {exc}")

    # --- fake device controls ------------------------------------------------------------------------

    def turn_knob(self, direction: int) -> None:
        """Turn the screen knob one step (+1 / -1), as a person turning it would; the fake device can also
        press it (0). Outside the local cycle this needs firmware whose HELLO has `test_knob` (patch 3, both builds
        from 2710bdd4 on); the step goes through the screen's own key queue, so stock pages save the page as
        after a real turn."""
        if direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0 or 1")
        if not self.fake:
            screen = self._screen
            if screen is None:
                raise RuntimeError("键盘屏幕未连接：先开始显示")
            if direction == 0:
                raise PermissionError("从电脑只能转动旋钮，按下只有模拟设备支持")
            runner = self._runner
            if runner is not None and runner.skip_stock_pages:
                # Firmware-injected steps bypass takeover and would leave the shared slot.
                self._standby_activity()
                runner.step_page(direction)
                return
            if not getattr(screen.capabilities, "test_knob", False):
                raise PermissionError("屏幕固件不支持从电脑转动旋钮，需要刷入新版固件")
            from ..errors import Neos75Error
            try:
                screen.inject_knob(direction)
            except Neos75Error as exc:
                raise RuntimeError(f"旋钮没有转动：{exc}") from exc
            return
        fake = self._fake_device
        if fake is None:
            raise RuntimeError("the fake screen is not running; start the runner first")
        if direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0 or 1")
        fake.knob(direction)

    def set_fake_keyboard(self, battery: int, charging: bool, link: int) -> None:
        if not self.fake or self._fake_device is None:
            raise PermissionError("fake device only")
        self._fake_device.keyboard_status = fake_keyboard_raw(battery, charging, link)

    # --- status --------------------------------------------------------------------------------------

    def mirror_jpeg(self) -> bytes | None:
        """The frame the screen shows now (as rendered), JPEG; None before the first frame."""
        runner = self._runner
        frame = runner.last_frame if runner is not None else None
        if (standby := getattr(runner, "standby", None)) and (standby.stage or standby.protected):
            if frame is None or not standby.valid(frame):
                return None
        if frame is None:
            return self._mirror[1] if self._mirror else None
        version = self._frame_version
        if self._mirror is None or self._mirror[0] != version:
            out = io.BytesIO()
            frame.save(out, "JPEG", quality=88)
            self._mirror = (version, out.getvalue())
        return self._mirror[1]

    def _keyboard(self) -> dict:
        runner = self._runner
        raw = dict(runner._keyboard) if runner is not None else {}
        simulated = {"simulated": True} if self.fake else {}
        if not raw:
            if self.keyboard.get("reported"):
                return dict(self.keyboard, live=False)
            return {"reported": False, **simulated}
        battery, link = raw.get("kb_battery"), raw.get("kb_link")
        if battery is None:
            return {"reported": False, "live": True, **simulated}
        connection = "bluetooth" if link and 1 <= link <= 3 else {4: "2.4g", 5: "wired"}.get(link, "unknown")
        return {"reported": True, "live": True, "battery": battery, "charging": bool(raw.get("kb_charging")),
                "link": link, "connection": connection, **simulated}

    def preview_data(self) -> dict:
        """Keyboard values for previews: the real keyboard's when known, else none (the pages' 86% sample
        must not look like a reading)."""
        k = self.keyboard
        if k.get("reported") and not k.get("simulated"):
            return {"kb_battery": k["battery"], "kb_charging": k["charging"], "kb_link": k["link"]}
        return {"kb_battery": None}

    def set_now_playing(self, body):
        self.external_media.push(body)
        return {"ok": True}

    def clear_now_playing(self):
        self.external_media.update(None)
        return {"ok": True}

    # --- widget data feeds & capabilities ------------------------------------------------------------

    def _on_feed_change(self, topic: str) -> None:
        runner = getattr(self, "_runner", None)
        if runner is not None:
            runner.wake_for_feed(topic)
        if topic != "traffic":
            env = self.feeds.get(topic)
            if topic == "typing" and env.get("state") == "ready":
                return
            # Metadata only: never copy task text or other private values into the SSE bus.
            self.bus.publish("feed", {"channel": topic, "rev": env["rev"], "state": env["state"]})

    def _refresh_keymap_feed(self) -> None:
        summary = feeds_mod.build_keymap_summary(self.knobs.config, self.kb.cached_summary_input())
        self.feeds.publish_system("keymap", summary)

    def list_feeds(self) -> dict:
        return self.feeds.describe()

    def push_feed(self, channel: str, body: object) -> dict:
        return self.feeds.push_external(channel, body)

    def clear_feed(self, channel: str, part: str | None = None) -> dict:
        return self.feeds.clear_external(channel, part=part)

    def list_capabilities(self) -> list[dict[str, Any]]:
        return self.capabilities.list_status()

    def _publish_capability_change(self, name: str, status: dict[str, Any], *, sync_sensitive: bool = False) -> dict[str, Any]:
        if self._runner is not None:
            self._runner.invalidate_feeds()
        if self.previewer is not None:
            if sync_sensitive and hasattr(self.previewer, "set_sensitive_topics"):
                self.previewer.set_sensitive_topics(self.capabilities.privacy_sensitive_topics())
            self.previewer.invalidate()
        self.bus.publish("capability", {"name": name, "capability": status})
        return status

    def update_capability(self, name: str, changes: Mapping[str, Any]) -> dict[str, Any]:
        with self._cycle_lock:
            status = self.capabilities.update_config(name, changes)
        with self._lock:
            merged_caps = dict(self.settings.capabilities)
            merged_caps[name] = self.capabilities.configs()[name]
            updated = Settings(**self.settings.to_dict()).update({"capabilities": merged_caps})
            self.settings = updated
            updated.save(self.settings_path)
        return self._publish_capability_change(name, status, sync_sensitive=True)

    def refresh_capability(self, name: str) -> dict[str, Any]:
        return self.capabilities.refresh(name)

    def clear_capability(self, name: str) -> dict[str, Any]:
        return self._publish_capability_change(name, self.capabilities.clear(name))

    # --- optional system-wide now playing (macOS, private MediaRemote framework) ---------------------

    def system_media_status(self) -> dict:
        from ..live import system_media
        return system_media.status()

    def install_system_media(self, source: str | None = None) -> dict:
        from ..live import system_media
        result = system_media.install(source)
        self.log("已启用系统媒体信息：读取所有播放器的曲目与进度")
        return result

    def uninstall_system_media(self) -> dict:
        from ..live import system_media
        result = system_media.uninstall()
        self.log("已关闭系统媒体信息，回退 Apple Music / Spotify")
        return result

    def refresh_permissions(self, pane: str | None = None) -> dict:
        """Retry macOS helpers whose previous attempt failed due to missing OS permissions."""
        if pane is not None and pane not in ("accessibility", "input_monitoring", "audio_capture", "automation"):
            raise ValueError(f"unknown permission pane: {pane!r}")
        retried: list[str] = []
        if pane in (None, "accessibility", "input_monitoring"):
            self.knobs.refresh_permissions()
            retried.append("knobs")
            self.bus.publish("knobs", {"config": self.knobs.config})
        if pane in (None, "audio_capture"):
            runner = self._runner
            if runner is not None and runner.retry_audio():
                retried.append("audio")
        return {
            "ok": True,
            "retried": retried,
            "knobs": self.knobs.status(),
            "providers": self.provider_status(),
        }

    def provider_status(self):
        runner = self._runner
        audio = runner.spectrum if runner else None
        media = runner.media if runner else None
        if media is None:
            external = self.external_media.snapshot()
            media_status = {"state": "ok" if external["has_media"] else "idle",
                           "native_state": "idle", "source": external.get("source"),
                           "app": external.get("app")}
        else:
            media_status = media.status
        return {"audio": audio.status if audio else {
                    "backend": "core_audio_tap" if sys.platform == "darwin" else "wasapi",
                    "state": "idle", "error": None, "signal_active": False},
                "media": media_status, "mac_helper_ready": helper_path() is not None if sys.platform == "darwin" else None}

    def status(self, port: int | None = None) -> dict:
        runner = self._runner
        screen = self._screen
        check = self._verification
        pages = self.selection()
        index = runner.index if runner is not None else None
        return {
            "api": API_VERSION,
            "render_backend": render.render_backend(),
            "providers": self.provider_status(),
            "service": {"pid": os.getpid(), "port": port, "fake": self.fake,
                        "uptime": round(time.time() - self.started_at), "clients": self.bus.subscribers},
            "device": {"state": self.device_state, "error": self.device_error, "error_code": self.device_error_code,
                       "fake": self.fake, **self.device_info,
                       "session_id": self._trace_id,
                       "verification": check.snapshot() if check and check.session_id == self._trace_id else None,
                       "display_trace": screen.display_trace() if screen is not None and hasattr(screen, "display_trace") else None,
                       "last_display_trace": self._last_display_trace,
                       **({"dual_hid": {"active": screen.dual_hid_active, "frames": screen.dual_hid_frames,
                                        "serialized": screen.dual_hid_serialized, "error": screen.dual_hid_error}}
                          if screen is not None and hasattr(screen, "dual_hid_active") else {}),
                       **({"backlight": dict(self.backlight)} if self.backlight is not None else {})},
            "keyboard": self.keyboard,
            "wired_sleep": self.wired_sleep.status() if self.wired_sleep is not None
            else {"enabled": False, "state": "disabled"},
            "runner": {
                "standby": runner.standby.status if getattr(runner, "standby", None) else {"state": "disabled"},
                "state": self.runner_state, "error": self.runner_error, "error_code": self.runner_error_code,
                "fps": runner.fps() if runner is not None else 0.0,
                "frames": runner.frames if runner is not None else 0,
                "regions": runner.regions if runner is not None else 0,
                "paged": runner.paged if runner is not None else None,
                "skip_stock_pages": bool(runner and runner.skip_stock_pages),
                "page_index": index,
                "page": pages[index]["entry"] if index is not None and index < len(pages) else None,
                "label": self.page_label(index) if index is not None else None,
                "visible": self.visible,
                "since": self.run_started,
            },
            "pages": pages,
            "settings": self.settings.to_dict(),
            "paths": {
                "root": str(library.ROOT),
                "custom_dir": str(library.CUSTOM_DIR),
                "data_dir": str(self.config.parent),
            },
        }

    def _tick_loop(self) -> None:
        """Once a second: keyboard changes, selection file edited by someone else, and a frame-rate tick."""
        while not self._closed.wait(TICK_S):
            try:
                self._record_display("sample", self._screen)
                self._update_verification()
                self.feeds.expire_due()
                self.companions.expire()
                if pip := self.pip_provider():
                    pip.expire()
                keyboard = self._keyboard()
                if keyboard != self.keyboard:
                    self.keyboard = keyboard
                    self.bus.publish("keyboard", keyboard)
                self._sync_wired_sleep_inputs()
                stamp = self._stamp()
                if stamp != self._selection_stamp:
                    self._selection_stamp = stamp
                    self._sync_cycle_topics()
                    self.bus.publish("selection", {"pages": self.selection()})
                runner = self._runner
                tick = {"fps": runner.fps() if runner else 0.0, "frames": runner.frames if runner else 0,
                        "page_index": runner.index if runner else None, "visible": self.visible,
                        "frame_version": self._frame_version}
                if tick != self._last_tick:
                    self._last_tick = tick
                    self.bus.publish("tick", tick)
            except Exception as exc:  # noqa: BLE001 - the ticker must survive
                self.log(f"tick: {exc!r}")


def dumps(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
