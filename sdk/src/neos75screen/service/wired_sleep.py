"""Desktop execution of the wired idle timer. No keyboard events are stored, just a
timestamp and a counter. All VIA and screen writes run under the controller lock.
Input callbacks only take the short activity lock, including during blocking I/O.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

RETRY_S = 10.0
PROXIMITY_NOTE = "有线下感应唤醒暂不支持，按键 / 旋钮 / 按钮唤醒"


class _AbortSleep(Exception):
    """The connection, timeout or activity changed while reading the keyboard."""


class WiredSleep:
    """One controller per service. When awake, an outstanding journal or backlight
    claim represents an unfinished restore. The two resources retry independently.
    """

    def __init__(self, kb, screen, recovery_path: Path, *, log=None,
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
        self.connection = "unknown"
        self.minutes: int | None = None
        self.sensing_ok = False
        self.sensing_reason: str | None = "活动感知未就绪"
        self.screen_available = False
        self._last_activity = clock()
        self._activity_seq = self._slept_seq = 0
        self._sleeping = self._keyboard_dark = self._screen_dark = False
        self._manual_screen = False
        self._screen_reason: str | None = None
        self._reason: str | None = None
        self._keyboard_retry = self._screen_retry = 0.0
        self._last_status: dict | None = None
        self._recovery = self._load_recovery()
        self._may_adopt = self._recovery is not None

    @property
    def needs_probe(self) -> bool:
        return self.enabled or self._recovery is not None

    def note_activity(self, source: str = "keyboard") -> None:
        with self._activity_lock:
            self._last_activity = self._clock()
            self._activity_seq += 1
        self._wake_event.set()

    def _activity(self) -> tuple[float, int]:
        with self._activity_lock:
            return self._last_activity, self._activity_seq

    def _reset_idle(self, now: float) -> None:
        with self._activity_lock:
            self._last_activity = max(self._last_activity, now)

    def suspend_stamp(self) -> tuple[float, float, int]:
        with self._activity_lock:
            return self._wall(), self._clock(), self._activity_seq

    def resume(self, stamp: tuple[float, float, int]) -> None:
        # QPC and GetTickCount64 include suspend. Only compensate time missing
        # from the monotonic clock, and never move a fresh keystroke backwards.
        wall, mono, seq = stamp
        with self._activity_lock:
            if self._activity_seq == seq:
                self._last_activity -= max(0, (self._wall() - wall) - (self._clock() - mono))
        self._wake_event.set()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if enabled == self.enabled:
                return
            self.enabled = enabled
            if enabled:
                self._reset_idle(self._clock())
            self._wake_event.set()

    def set_connection(self, connection: str) -> None:
        with self._lock:
            if connection == self.connection:
                return
            self.connection = connection
            self._keyboard_retry = 0.0
            if connection == "wired":
                self._reset_idle(self._clock())
            self._wake_event.set()

    def set_minutes(self, minutes: int | None) -> None:
        with self._lock:
            self.minutes = minutes if type(minutes) is int and 1 <= minutes <= 60 else None
            self._wake_event.set()

    def set_sensing(self, ok: bool, reason: str | None = None) -> None:
        with self._lock:
            reason = None if ok else reason or "活动感知不可用"
            if (self.sensing_ok, self.sensing_reason) == (ok, reason):
                return
            if ok:
                self._reset_idle(self._clock())
            self.sensing_ok, self.sensing_reason = ok, reason
            self._wake_event.set()

    def set_screen_available(self, available: bool) -> None:
        with self._lock:
            if self.screen_available == available:
                return
            self.screen_available = available
            if available:
                self._screen_retry = 0.0
            self._wake_event.set()

    def change_lighting(self, write: Callable[[dict | None], dict]) -> dict:
        """Serialize manual writes with sleep. Rejected or failed writes keep the journal."""
        with self._lock:
            result = write(self._recovery)
            if self._recovery:
                self._clear_recovery()
            self._reset_idle(self._clock())
            return result

    def change_backlight(self, write: Callable[[], dict]) -> dict:
        with self._lock:
            result = write()
            self._manual_screen = self._sleeping
            self._screen_dark = False
            self._screen_reason = None
            return result

    def screen_left_slot(self) -> None:
        with self._lock:
            if self._screen_dark:
                self._screen.forget()
                self._screen_dark = False
                self._screen_reason = "小屏已切到原厂页" if self._sleeping else None

    def start(self) -> None:
        if self._thread is None:
            self._stopped.clear()
            self._thread = threading.Thread(target=self._run, name="neos75-wired-sleep", daemon=True)
            self._thread.start()

    def shutdown(self) -> None:
        self._stopped.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None
        with self._lock:
            self._sleeping = self._may_adopt = False
            self._keyboard_retry = self._screen_retry = 0.0
            self._restore(self._clock())

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self.tick()
            except Exception as exc:  # a failed port must not kill the worker
                self._log(f"wired sleep: {exc!r}")
            self._wake_event.wait(0.5 if self.needs_probe or self._screen_dark else None)
            self._wake_event.clear()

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
        last, seq = self._activity()
        if self._sleeping:
            if self.enabled and self.sensing_ok and self.connection == "wired" and seq == self._slept_seq:
                if not self._screen_dark and not self._manual_screen and now >= self._screen_retry:
                    self._claim_screen(now)
                return
            self._sleeping = False
            self._manual_screen = False
            self._screen_reason = None
            self._screen_retry = 0.0
            self._reset_idle(now)

        if self._recovery or self._screen_dark:
            self._restore(now)
            if self._sleeping or self._recovery or self._screen_dark:
                return
            last, seq = self._activity()
        if not self.enabled:
            self._reason = None
        elif self.connection != "wired":
            self._reason = "未检测到有线键盘" if self.connection == "unknown" else "无线连接由键盘管理休眠"
        elif not self.sensing_ok:
            self._reset_idle(now)
            self._reason = self.sensing_reason
        elif self.minutes is None:
            self._reason = "正在读取休眠时间"
        elif now >= self._keyboard_retry:
            self._reason = None
            if now - last >= self.minutes * 60:
                self._enter(now, seq)

    def _enter(self, now: float, seq: int) -> None:
        def before_dark(state: dict) -> None:
            self.connection = state["connection"]
            self.set_minutes(state.get("minutes"))
            last, current = self._activity()
            if (self.connection != "wired" or not self.minutes or now - last < self.minutes * 60
                    or current != seq or self._stopped.is_set()):
                raise _AbortSleep
            self._persist_recovery(state)
            if self._activity()[1] != seq:
                self._clear_recovery()
                raise _AbortSleep

        try:
            self._kb.wired_sleep_enter(before_dark)
        except _AbortSleep:
            return
        except Exception as exc:
            # If the device write may have succeeded, the committed journal
            # triggers restoration on the next tick even without a keypress.
            self._reason = f"无法进入休眠：{exc}"
            self._keyboard_retry = now if self._recovery else now + RETRY_S
            return
        self._begin_sleep(now, seq)

    def _begin_sleep(self, now: float, seq: int) -> None:
        self._keyboard_dark = True
        self._may_adopt = False
        if self._activity()[1] != seq or self._stopped.is_set():
            self._restore(now)
            return
        self._sleeping = True
        self._slept_seq = seq
        self._reason = None
        self._claim_screen(now)

    def _claim_screen(self, now: float) -> None:
        if not self.screen_available:
            self._screen_reason = "小屏未关（实时显示未运行或固件不支持）"
        else:
            try:
                result = self._screen.claim()
                if result.get("ok"):
                    self._screen_dark = True
                    self._screen_reason = None
                    return
                self._screen_reason = result.get("reason") or "小屏未关"
            except Exception as exc:
                self._screen_reason = f"小屏息屏失败：{exc}"
        self._screen_retry = now + RETRY_S

    def _restore(self, now: float) -> None:
        if self._screen_dark and now >= self._screen_retry:
            try:
                self._screen.release()
            except Exception as exc:
                self._screen_reason = f"恢复小屏亮度失败：{exc}"
                self._screen_retry = now + RETRY_S
            else:
                self._screen_dark = False
                self._screen_reason = None
                self._reset_idle(now)

        record = self._recovery
        if not record or now < self._keyboard_retry:
            return
        if self.connection not in ("wired", "2.4g"):
            self._reason = "等待键盘重连后恢复灯光"
            return
        try:
            # Only an uninterrupted idle period after a crash can be adopted.
            # A failed restore, unplug or keypress always requires a real wake.
            if self._may_adopt and self.enabled and self.connection == "wired" and self.sensing_ok:
                seq = self._activity()[1]
                if seq == 0 and self._wall() - record["slept_at"] >= record["minutes"] * 60:
                    state = self._kb.wired_sleep_inspect(record)
                    self.set_minutes(state.get("minutes"))
                    dark = {**record["lighting"], "brightness": 0}
                    if (state["connection"] == "wired" and state["lighting"] == dark and self.minutes
                            and self._wall() - record["slept_at"] >= self.minutes * 60):
                        self._begin_sleep(now, seq)
                        return
            self._may_adopt = False
            self._kb.wired_sleep_wake(record)
            self._clear_recovery()
            self._reset_idle(now)
            self._reason = None
        except Exception as exc:
            self._may_adopt = False
            self._reason = f"恢复键盘灯失败：{exc}"
            self._keyboard_retry = now + RETRY_S

    def _load_recovery(self) -> dict | None:
        try:
            data = json.loads(self._recovery_path.read_text(encoding="utf-8"))
            if (data["version"] == 2 and isinstance(data["device"], str) and data["device"]
                    and type(data["minutes"]) is int and 1 <= data["minutes"] <= 60
                    and isinstance(data["slept_at"], (int, float))
                    and all(type(data["lighting"][k]) is int and 0 <= data["lighting"][k] <= 255
                            for k in ("brightness", "effect", "speed", "hue", "saturation"))):
                return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self._log("有线休眠恢复记录不可用，跳过自动恢复")
        return None

    def _persist_recovery(self, state: dict) -> None:
        data = {"version": 2, "device": state["device"], "lighting": dict(state["lighting"]),
                "minutes": self.minutes, "slept_at": self._wall()}
        self._recovery_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._recovery_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(self._recovery_path)
        self._recovery = data

    def _clear_recovery(self) -> None:
        self._recovery_path.unlink(missing_ok=True)
        self._recovery = None
        self._may_adopt = self._keyboard_dark = False
        self._keyboard_retry = 0.0

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = self._clock() if now is None else now
        if self._sleeping:
            state = "sleeping"
        elif self._recovery or self._screen_dark:
            state = "degraded"
        elif not self.enabled:
            state = "disabled"
        elif self._reason:
            state = "degraded"
        else:
            state = "armed"
        idle = max(0.0, now - self._activity()[0]) if state == "armed" else 0
        remaining = max(0, round(self.minutes * 60 - idle)) if state == "armed" and self.minutes else None
        return {
            "enabled": self.enabled, "state": state, "connection": self.connection,
            "minutes": self.minutes, "idle_seconds": round(idle), "remaining_seconds": remaining,
            "sensing_ok": self.sensing_ok, "keyboard_dark": self._keyboard_dark,
            "screen_dark": self._screen_dark, "reason": self._reason or self._screen_reason,
            "proximity_wake": "unsupported_wired", "proximity_note": PROXIMITY_NOTE,
        }
