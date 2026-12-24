"""Wired sleep: the desktop executes the vendor sleep timer while the keyboard is wired.

The keyboard firmware only runs its sleep logic (idle timer -> keyboard lights and screen off)
on Bluetooth / 2.4G; wired, the "休眠时间" setting (VIA system item 7) is stored but never
executed. When `wired_sleep_enabled` is on, this controller mirrors the wireless behaviour from
the desktop, on Windows and macOS alike:

- the timer counts only Neos75 activity (keys, both knobs, keyboard buttons). Mouse movement,
  lock screen, display sleep and media playback neither reset it nor wake the keyboard;
- the duration is item 7 itself (no second setting); only the desktop-execution toggle is ours;
- at the deadline the keyboard RGB brightness goes to 0 temporarily (save=False, no flash
  write) and the screen backlight is claimed dark through the engine's arbitration, so the
  automation standby and wired sleep never fight over the backlight;
- Neos75 activity restores the snapshot, unless the lighting was changed by hand meanwhile;
- a recovery snapshot is persisted before darkening, so a crash or kill cannot leave the
  keyboard dark forever: the next start restores it, or adopts the sleeping state if the idle
  time still exceeds the timer;
- fail-safe: if device activity sensing is unavailable (no permission, helper failure), the
  keyboard never sleeps, so it cannot go dark while typing.

Known deviation from wireless: proximity wake is NOT supported wired yet. The proximity switch
(item 9) is readable, but no read-only channel for the sensor state is known (candidates: the
unparsed bytes of the 26-byte keyboard-status telemetry, other VIA system items, screen
firmware events). Until that is verified on hardware, wired wake is keys / knobs / buttons
only. The UI and docs say so explicitly.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

RETRY_S = 10.0
PROXIMITY_NOTE = "有线下感应唤醒暂不支持，按键 / 旋钮 / 按钮唤醒"


class _AbortSleep(Exception):
    """Raised from the before-dark hook when fresh keyboard state says do not sleep yet."""

    def __init__(self, minutes: int | None, connection: str) -> None:
        super().__init__("sleep aborted by fresh keyboard state")
        self.minutes = minutes
        self.connection = connection


class WiredSleep:
    """State machine + timer. Ports are injected so tests need no hardware:

    - `kb`: wired_sleep_read() / wired_sleep_enter(before_dark) / wired_sleep_wake(snapshot)
      (KeyboardControl);
    - `screen`: claim() -> {ok, reason?}, release(), forget(), snapshot() -> dict | None
      (the engine's backlight arbitration);
    - `recovery_path`: where the crash-recovery snapshot lives.
    """

    def __init__(self, kb, screen, recovery_path: Path, *, log=None,  # noqa: ANN001
                 on_status: Callable[[dict], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self._kb = kb
        self._screen = screen
        self._recovery_path = Path(recovery_path)
        self._log = log or (lambda message: None)
        self._on_status = on_status
        self._clock = clock
        self._wall = wall_clock
        self._lock = threading.RLock()
        self._activity_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()

        self.enabled = False
        self.connection = "unknown"      # wired | 2.4g | bluetooth | unknown
        self.minutes: int | None = None  # VIA item 7, cached; refreshed on read/enter/set
        self.sensing_ok = False
        self.sensing_reason: str | None = "活动感知未就绪"
        self.screen_available = False

        now = clock()
        self._last_activity = now
        self._sleeping = False
        self._slept_at: float | None = None
        self._snapshot: dict | None = None        # lighting before darkening
        self._keyboard_dark = False
        self._screen_dark = False
        self._screen_reason: str | None = None
        self._manual_lighting = False
        self._manual_screen = False
        self._reason: str | None = None
        self._retry_at = 0.0
        self._wake_retry_at = 0.0
        self._last_status: dict | None = None
        self._recovery: dict | None = self._load_recovery()
        self._activity_since_recovery = False
        self._activity_seq = 0
        self._slept_seq = 0

    # --- inputs (any thread; activity must never block on I/O) --------------------------------

    def note_activity(self, source: str = "keyboard") -> None:
        """A Neos75 key / knob / button pulse. Only the timestamp is kept; no key data exists here."""
        with self._activity_lock:
            self._last_activity = self._clock()
            self._activity_seq += 1
        self._activity_since_recovery = True
        self._wake_event.set()

    @property
    def last_activity(self) -> float:
        with self._activity_lock:
            return self._last_activity

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if enabled == self.enabled:
                return
            self.enabled = enabled
            if enabled:
                # Enabling is not keyboard activity, but the timer starts now: the user may
                # have been idle for an hour already and must not sleep instantly.
                with self._activity_lock:
                    self._last_activity = self._clock()
            self._wake_event.set()

    def set_connection(self, connection: str) -> None:
        with self._lock:
            if connection == self.connection:
                return
            was = self.connection
            self.connection = connection
            if connection == "wired" and was != "wired" and not self._sleeping:
                # Re-plugging starts a fresh idle window.
                with self._activity_lock:
                    self._last_activity = self._clock()
            self._wake_event.set()

    def set_minutes(self, minutes: int | None) -> None:
        """Item 7 changed (through this app). Re-evaluated on the next tick against idle time."""
        with self._lock:
            if minutes is not None and 1 <= int(minutes) <= 60:
                self.minutes = int(minutes)
            self._wake_event.set()

    def set_sensing(self, ok: bool, reason: str | None = None) -> None:
        with self._lock:
            self.sensing_ok = bool(ok)
            self.sensing_reason = None if ok else (reason or "活动感知不可用")
            self._wake_event.set()

    def set_screen_available(self, available: bool) -> None:
        with self._lock:
            self.screen_available = bool(available)
            if available:
                self._retry_at = 0.0
            self._wake_event.set()

    def note_system_suspend_elapsed(self, seconds: float) -> None:
        """The PC slept: keyboard idle time kept running (mouse wake must not wake the keyboard,
        and monotonic clocks may not count suspend time, so shift the activity stamp back)."""
        if seconds > 0 and not self._sleeping:
            with self._activity_lock:
                self._last_activity -= seconds
            self._wake_event.set()

    def manual_lighting_override(self) -> None:
        """The user set the keyboard lighting through the app while sleeping: do not overwrite."""
        with self._lock:
            if self._sleeping:
                self._manual_lighting = True
                self._snapshot = None
                self._keyboard_dark = False
                self._persist_recovery()

    def manual_screen_override(self) -> None:
        """The user set the screen backlight by hand while sleeping: release our claim silently."""
        with self._lock:
            if self._sleeping:
                self._manual_screen = True
                self._screen_dark = False
                self._screen_reason = None

    def screen_left_slot(self) -> None:
        """The screen left the realtime slot; firmware restored stock brightness."""
        with self._lock:
            if self._screen_dark:
                self._screen_dark = False
                self._screen_reason = "小屏未关（原厂页）"
                self._screen.forget()

    # --- lifecycle -----------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stopped.clear()
        self._thread = threading.Thread(target=self._run, name="neos75-wired-sleep", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        """Normal exit: restore lights/screen before the service goes away."""
        self._stopped.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None
        with self._lock:
            if self._sleeping or self._recovery:
                self._wake_locked(self._clock(), reason="shutdown")

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the controller must survive port failures
                self._log(f"wired sleep: {exc!r}")
            self._wake_event.wait(0.5)
            self._wake_event.clear()

    # --- state machine ---------------------------------------------------------------------------

    def tick(self, now: float | None = None) -> dict:
        now = self._clock() if now is None else now
        with self._lock:
            self._tick_locked(now)
            status = self.status(now)
        if self._on_status is not None and status != self._last_status:
            self._last_status = status
            self._on_status(status)
        return status

    def _tick_locked(self, now: float) -> None:
        idle = now - self.last_activity
        if self._sleeping:
            if self._activity_seq != self._slept_seq:
                # Screen-claim retries must not delay waking; only a failed wake backs off.
                if now >= self._wake_retry_at:
                    self._wake_locked(now, reason="activity")
                return
            if self.connection != "wired":
                self._leave_wired_locked(now)
                return
            if not self.enabled:
                self._wake_locked(now, reason="disabled")
                return
            # Still sleeping: keep trying to darken the screen if it was not dark yet.
            if not self._screen_dark and not self._manual_screen and now >= self._retry_at:
                self._claim_screen_locked(now)
            return

        if self._recovery:
            self._recover_locked(now)
            return
        if not self.enabled:
            self._reason = None
            return
        if self.connection != "wired":
            self._reason = "非有线连接，桌面端不执行" if self.connection != "unknown" else "未检测到有线键盘"
            return
        if not self.sensing_ok:
            # Fail-safe: unknown activity during the outage must not count as idle.
            with self._activity_lock:
                self._last_activity = now
            self._reason = self.sensing_reason or "活动感知不可用，不执行休眠"
            return
        if self.minutes is None:
            self._reason = "正在读取休眠时间"
            return
        self._reason = None
        if idle >= self.minutes * 60 and now >= self._retry_at:
            self._enter_locked(now, idle)

    def _enter_locked(self, now: float, idle: float) -> None:
        def before_dark(state: dict) -> None:
            # Fresh values from the same VIA session: a longer timer set in Aula Hub, or a
            # connection change, aborts before anything is written.
            if state["connection"] != "wired":
                raise _AbortSleep(state.get("minutes"), state["connection"])
            fresh = state.get("minutes")
            if fresh is not None and idle < int(fresh) * 60:
                raise _AbortSleep(int(fresh), state["connection"])
            self._snapshot = dict(state["lighting"])
            self._persist_recovery(minutes=fresh)

        try:
            result = self._kb.wired_sleep_enter(before_dark)
        except _AbortSleep as abort:
            self.minutes = abort.minutes if abort.minutes is not None else self.minutes
            self.connection = abort.connection
            self._snapshot = None
            self._clear_recovery()
            return
        except Exception as exc:  # noqa: BLE001 - degrade and retry; recovery file (if written) heals
            self._reason = f"关闭键盘灯失败：{exc}"
            self._retry_at = now + RETRY_S
            if self._snapshot is not None:
                self._recovery = self._load_recovery()
            return
        self.minutes = result.get("minutes", self.minutes)
        self._sleeping = True
        self._slept_at = now
        self._slept_seq = self._activity_seq
        self._keyboard_dark = True
        self._manual_lighting = self._manual_screen = False
        self._reason = None
        self._log("wired sleep: keyboard idle, lights and screen off")
        self._claim_screen_locked(now)

    def _claim_screen_locked(self, now: float) -> None:
        if not self.screen_available:
            self._screen_reason = "小屏未关（实时显示未运行）"
            self._retry_at = now + RETRY_S
            return
        try:
            result = self._screen.claim()
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "reason": f"小屏息屏失败：{exc}"}
        if result.get("ok"):
            self._screen_dark = True
            self._screen_reason = None
        else:
            self._screen_dark = False
            self._screen_reason = result.get("reason") or "小屏未关"
            self._retry_at = now + RETRY_S

    def _wake_locked(self, now: float, *, reason: str) -> None:
        snapshot = self._snapshot
        if snapshot is None and self._recovery:
            snapshot = self._recovery.get("lighting")
        restored = True
        if snapshot is not None and not self._manual_lighting:
            try:
                self._kb.wired_sleep_wake(snapshot)
            except Exception as exc:  # noqa: BLE001 - keep the snapshot and retry
                restored = False
                self._reason = f"恢复键盘灯失败：{exc}"
                self._wake_retry_at = now + RETRY_S
        if self._screen_dark and not self._manual_screen:
            try:
                self._screen.release()
            except Exception as exc:  # noqa: BLE001
                self._log(f"wired sleep: screen release failed: {exc!r}")
        self._screen_dark = False
        self._screen_reason = None
        if restored:
            self._sleeping = False
            self._slept_at = None
            self._snapshot = None
            self._keyboard_dark = False
            self._manual_lighting = self._manual_screen = False
            self._reason = None
            self._clear_recovery()
            with self._activity_lock:
                self._last_activity = max(self._last_activity, now)
            if reason == "activity":
                self._log("wired sleep: keyboard activity, lights and screen restored")

    def _leave_wired_locked(self, now: float) -> None:
        """Switched to wireless or unplugged while sleeping.

        Wireless: hand the lights back (VIA works over the 2.4G receiver) and clear our state;
        the factory logic owns sleep from here. Unplugged/unknown: keep the recovery snapshot
        and restore or re-adopt when the keyboard comes back wired."""
        if self.connection in ("2.4g", "bluetooth"):
            self._wake_locked(now, reason="wireless")
            if not self._sleeping:
                self._reason = "非有线连接，桌面端不执行"
            return
        if self._screen_dark:
            self._screen.forget()
            self._screen_dark = False
        self._sleeping = False
        self._slept_at = None
        self._keyboard_dark = False
        self._reason = "键盘已断开，等待重连后恢复灯光"
        self._activity_since_recovery = False
        # _snapshot/_recovery stay: _recover_locked runs when wired again.

    def _recover_locked(self, now: float) -> None:
        """A recovery snapshot exists but we are not (yet) sleeping: crashed/killed mid-sleep,
        or the keyboard was unplugged while dark."""
        if self.connection not in ("wired", "2.4g"):
            self._reason = "等待键盘重连后恢复灯光" if self.connection == "unknown" else None
            return
        if now < self._retry_at:
            return
        recovery = self._recovery or {}
        snapshot = recovery.get("lighting")
        minutes = recovery.get("minutes") or self.minutes
        slept_wall = recovery.get("slept_at") or 0
        still_idle = (self._wall() - slept_wall) if slept_wall else 0
        adopt = (self.enabled and self.connection == "wired" and self.sensing_ok
                 and minutes and still_idle >= int(minutes) * 60
                 and not self._activity_since_recovery)
        if adopt and snapshot is not None:
            try:
                state = self._kb.wired_sleep_read()
            except Exception as exc:  # noqa: BLE001
                self._reason = f"恢复休眠状态失败：{exc}"
                self._retry_at = now + RETRY_S
                return
            now_light = state["lighting"]
            manual = now_light["brightness"] != 0 or any(
                now_light[k] != snapshot.get(k) for k in ("effect", "speed", "hue", "saturation"))
            if not manual:
                self._snapshot = dict(snapshot)
                self._sleeping = True
                self._slept_at = now
                self._slept_seq = self._activity_seq
                self._keyboard_dark = True
                self._manual_lighting = self._manual_screen = False
                self._reason = None
                self._log("wired sleep: adopted sleeping state after restart")
                self._claim_screen_locked(now)
                return
            self._log("wired sleep: lighting was changed by hand, recovery snapshot dropped")
            self._clear_recovery()
            with self._activity_lock:
                self._last_activity = now
            return
        # Otherwise restore the lights (also when the feature was turned off meanwhile).
        self._sleeping = True
        self._slept_at = now
        self._snapshot = dict(snapshot) if snapshot else None
        self._wake_locked(now, reason="recovery")

    # --- recovery snapshot ---------------------------------------------------------------------

    def _load_recovery(self) -> dict | None:
        try:
            data = json.loads(self._recovery_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("lighting") else None

    def _persist_recovery(self, minutes: int | None = None) -> None:
        data = {"version": 1, "lighting": self._snapshot,
                "minutes": minutes if minutes is not None else self.minutes,
                "slept_at": self._wall(),
                "screen_base": self._screen.snapshot()}
        try:
            self._recovery_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._recovery_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._recovery_path)
            self._recovery = data
        except OSError as exc:
            self._log(f"wired sleep: cannot persist recovery snapshot: {exc!r}")

    def _clear_recovery(self) -> None:
        self._recovery = None
        try:
            self._recovery_path.unlink(missing_ok=True)
        except OSError:
            pass

    # --- status ----------------------------------------------------------------------------------

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = self._clock() if now is None else now
        idle = max(0.0, now - self.last_activity)
        if self._sleeping:
            state = "sleeping"
        elif not self.enabled and not self._recovery:
            state = "disabled"
        elif self._reason:
            state = "degraded"
        elif self.enabled:
            state = "armed"
        else:
            state = "degraded"
        remaining = None
        if state == "armed" and self.minutes:
            remaining = max(0, round(self.minutes * 60 - idle))
        reason = self._reason
        if self._sleeping and self._screen_reason:
            reason = self._screen_reason
        elif self._sleeping and not self.sensing_ok:
            reason = "活动感知已失效，按键仍可唤醒" if self.sensing_reason else reason
        return {
            "enabled": self.enabled,
            "state": state,
            "connection": self.connection,
            "minutes": self.minutes,
            "idle_seconds": round(idle),
            "remaining_seconds": remaining,
            "sensing_ok": self.sensing_ok,
            "keyboard_dark": self._keyboard_dark,
            "screen_dark": self._screen_dark,
            "reason": reason,
            "proximity_wake": "unsupported_wired",
            "proximity_note": PROXIMITY_NOTE,
        }
