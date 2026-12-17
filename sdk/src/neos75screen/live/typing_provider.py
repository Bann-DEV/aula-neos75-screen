"""Privacy-safe opt-in typing cadence provider (WPM, daily peak, daily count, active streak).

Hard privacy guarantees:
- Opt-in (`opt_in = True`, `privacy_sensitive = True`): `enabled` defaults to `False`.
- `record_keypress()` accepts ZERO arguments and stores ONLY monotonic timestamps in a bounded
  10-second deque plus aggregate integers (`today_count`, `peak`, `streak_start`). No virtual-key
  code, scan code, character, or application title is ever accepted, inspected, or persisted.
- When disabled, publishes `state="disabled"`, stops any OS key-pulse hook, and ignores all pulses.
- When idle for > 5 s, WPM and streak decay to 0 and the decay thread sleeps with zero idle CPU.
"""
from __future__ import annotations

import contextlib
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import knobpress
from .capabilities import FeedProvider

WINDOW_S = 10.0
IDLE_S = 5.0
DECAY_INTERVAL_S = 0.5
MAX_WINDOW_EVENTS = 500

_AUTO_HOOK = object()


class TypingProvider(FeedProvider):
    """Publishes `typing` (`{wpm, peak, count, streak_s}`) while opt-in enabled and subscribed."""

    name = "typing"
    title = "打字节奏统计"
    description = "仅在开启后统计 10 秒窗口敲击频率与当日敲击总数，绝不记录任何键值或字符。"
    topic_prefix = "typing"
    exact_topic = True
    opt_in = True
    privacy_sensitive = True

    def __init__(
        self,
        hub: Any,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        local_date: Callable[[], tuple[int, int, int]] | None = None,
        decay_interval: float = DECAY_INTERVAL_S,
        pulse_hook_factory: Any = _AUTO_HOOK,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log)
        self._now = now
        self._wall = wall
        self._local_date = local_date or (lambda: time.localtime(self._wall())[:3])
        self._decay_interval = max(0.02, float(decay_interval))
        self._pulse_hook_factory: Callable[[Callable[[], None]], Any] | None = (
            (knobpress.KeyPulseHook if sys.platform == "win32" else None)
            if pulse_hook_factory is _AUTO_HOOK
            else pulse_hook_factory
        )
        self._cond = threading.Condition(self._lock)
        self._closed = False

        # Strictly keyless aggregate metrics only.
        self._day: tuple[int, int, int] = self._local_date()
        self._window: deque[float] = deque(maxlen=MAX_WINDOW_EVENTS)
        self._today_count = 0
        self._peak = 0
        self._streak_start: float | None = None
        self._last_key_at: float | None = None
        self._last_published: dict[str, int] | None = None

        self._hook: Any = None
        self._thread: threading.Thread | None = None
        self._stop_worker = False

        if hasattr(self.hub, "clear_provider"):
            self.hub.clear_provider(self.topic_prefix, state="disabled")

    def _clear_window_locked(self) -> None:
        self._window.clear()
        self._streak_start = self._last_key_at = self._last_published = None

    def _apply_runtime(self, want_active: bool, payload: dict[str, int] | None = None, clear_state: str | None = None) -> None:
        if want_active:
            self._start_runtime()
            if payload is not None:
                self.hub.publish_provider(self.topic_prefix, payload, state="ready")
        else:
            self._stop_runtime()
            if clear_state is not None:
                self.hub.clear_provider(self.topic_prefix, state=clear_state)

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        publish_payload: dict[str, int] | None = None
        with self._lock:
            self._config = validated
            enabled = self._is_enabled_locked()
            want_active = enabled and bool(self._active_keys) and not self._closed
            if not enabled:
                self._clear_window_locked()
                self._error, self._state = None, "disabled"
            elif want_active:
                publish_payload = self._evaluate_locked(float(self._now()))
                self._last_published, self._state = dict(publish_payload), "ready"
            else:
                self._last_published, self._state = None, "idle"
        self._apply_runtime(want_active, publish_payload, clear_state=None if enabled else "disabled")

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        clear_state: str | None = None
        with self._lock:
            enabled, _, matched = self._sync_cycle_locked(cycle_keys)
            want_active = enabled and bool(self._active_keys) and not self._closed
            if enabled and not matched:
                self._clear_window_locked()
                clear_state = "empty"
        self._apply_runtime(want_active, clear_state=clear_state)

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        publish_payload: dict[str, int] | None = None
        with self._lock:
            enabled, _, matched = self._sync_active_locked(active_keys, keep_when_disabled=True)
            want_active = enabled and bool(matched) and not self._closed
            if want_active:
                publish_payload = self._evaluate_locked(float(self._now()))
                self._last_published, self._state = dict(publish_payload), "ready"
            elif enabled:
                self._last_published = None
        self._apply_runtime(want_active, publish_payload)

    def record_keypress(self) -> None:
        """Record one anonymous key-down pulse. Takes zero arguments and stores no key identity."""
        publish_payload: dict[str, int] | None = None
        with self._lock:
            if not self._is_enabled_locked() or self._closed:
                return
            t = float(self._now())
            self._maybe_reset_day_locked()
            if self._last_key_at is not None and (t - self._last_key_at) > IDLE_S:
                self._window.clear()
                self._streak_start = None
            cutoff = t - WINDOW_S
            while self._window and self._window[0] < cutoff:
                self._window.popleft()
            self._window.append(t)
            self._today_count += 1
            if self._streak_start is None:
                self._streak_start = t
            self._last_key_at = t

            payload = self._compute_payload_locked(t)
            if self._active_keys:
                publish_payload = self._track_publish_locked(payload)
                self._cond.notify_all()
        if publish_payload is not None:
            self.hub.publish_provider(self.topic_prefix, publish_payload, state="ready")

    def tick(self) -> dict[str, int] | None:
        """Evaluate window decay and daily rollover at current clock; publish if subscribed & changed."""
        publish_payload: dict[str, int] | None = None
        with self._lock:
            if not self._is_enabled_locked() or self._closed:
                return None
            payload = self._evaluate_locked(float(self._now()))
            if self._active_keys:
                publish_payload = self._track_publish_locked(payload)
        if publish_payload is not None:
            self.hub.publish_provider(self.topic_prefix, publish_payload, state="ready")
        return payload

    def refresh(self) -> None:
        publish_payload: dict[str, int] | None = None
        with self._lock:
            if not self._is_enabled_locked() or self._closed:
                return
            payload = self._evaluate_locked(float(self._now()))
            if self._active_keys:
                self._last_published, self._state, publish_payload = dict(payload), "ready", payload
        if publish_payload is not None:
            self.hub.publish_provider(self.topic_prefix, publish_payload, state="ready")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active_keys.clear()
        self._stop_runtime()

    # --- metrics & decay internals -------------------------------------------

    def _track_publish_locked(self, payload: dict[str, int]) -> dict[str, int] | None:
        self._state = "ready"
        if payload != self._last_published:
            self._last_published = dict(payload)
            return payload
        return None

    def _maybe_reset_day_locked(self) -> None:
        today = self._local_date()
        if today != self._day:
            self._day = today
            self._window.clear()
            self._today_count = self._peak = 0
            self._streak_start = self._last_key_at = None

    def _compute_payload_locked(self, t: float) -> dict[str, int]:
        wpm = int(round(len(self._window) * 6.0 / 5.0))
        self._peak = max(self._peak, wpm)
        streak_s = int(max(0.0, t - self._streak_start)) if self._streak_start is not None else 0
        return {"wpm": wpm, "peak": int(self._peak), "count": int(self._today_count), "streak_s": streak_s}

    def _evaluate_locked(self, t: float) -> dict[str, int]:
        self._maybe_reset_day_locked()
        if self._last_key_at is not None and (t - self._last_key_at) > IDLE_S:
            self._window.clear()
            self._streak_start = None
        else:
            cutoff = t - WINDOW_S
            while self._window and self._window[0] < cutoff:
                self._window.popleft()
        return self._compute_payload_locked(t)

    # --- hook & decay thread lifecycle ---------------------------------------

    def _start_runtime(self) -> None:
        with self._lock:
            if self._closed or not self._is_enabled_locked() or not self._active_keys:
                return
            if self._thread is None or not self._thread.is_alive():
                self._stop_worker = False
                self._thread = threading.Thread(target=self._decay_loop, name="neos75-typing-decay", daemon=True)
                self._thread.start()
            else:
                self._cond.notify_all()
            factory = self._pulse_hook_factory if self._hook is None else None

        if factory is not None:
            try:
                hook = factory(self.record_keypress)
                hook.start()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._error = str(exc)
                self.log(f"typing key-pulse hook unavailable: {exc}")
                return
            stop_extra = False
            with self._lock:
                if self._closed or not self._is_enabled_locked() or not self._active_keys or self._hook is not None:
                    stop_extra = True
                else:
                    self._hook, self._error = hook, None
            if stop_extra:
                with contextlib.suppress(Exception):
                    hook.stop()

    def _stop_runtime(self) -> None:
        with self._lock:
            self._stop_worker = True
            self._cond.notify_all()
            thread, hook = self._thread, self._hook
            self._thread = self._hook = None
        if hook is not None:
            with contextlib.suppress(Exception):
                hook.stop()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)

    def _decay_loop(self) -> None:
        while True:
            publish_payload: dict[str, int] | None = None
            with self._lock:
                while not self._stop_worker and not (self._window or self._streak_start is not None):
                    self._cond.wait()
                if self._stop_worker:
                    return
                self._cond.wait(timeout=self._decay_interval)
                if self._stop_worker:
                    return
                if not self._is_enabled_locked() or not self._active_keys:
                    continue
                publish_payload = self._track_publish_locked(self._evaluate_locked(float(self._now())))
            if publish_payload is not None:
                self.hub.publish_provider(self.topic_prefix, publish_payload, state="ready")


def apply(ctx):
    return ctx.create(TypingProvider)
