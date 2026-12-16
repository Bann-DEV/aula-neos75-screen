"""Frame pacing shared by the HTML page catalog and live renderer."""
from __future__ import annotations

import math
import sys
import threading
import time

MIN_FPS = 0.1
DEFAULT_FPS = 12.0
# The Neos75 GUI schedules LVGL redraws every 15 ms (docs/FIRMWARE.md).
# HELLO has no panel Hz field. A frame-done signals handoff to the GUI, not scan-out.
GUI_REFRESH_S = 0.015
MAX_FPS = 1.0 / GUI_REFRESH_S


def wait_for_frame(wake: threading.Event, delay: float) -> None:
    """Use a high-resolution short sleep on Windows without changing the system timer."""
    if delay <= 0:
        return
    if sys.platform != "win32" or delay > 0.045:
        wake.wait(delay)
    else:
        # Windows Event.wait can round a 1 ms remainder up to a full 15.6 ms
        # tick. Keep the uninterruptible portion within one GUI refresh.
        until = time.perf_counter() + delay
        while delay > 0 and not wake.is_set():
            time.sleep(min(delay, GUI_REFRESH_S))
            delay = until - time.perf_counter()


def page_rates(fps: float = 0, maximum: float = 0) -> tuple[float, float]:
    """Initial and maximum live rates. Both page hints are optional."""
    ceiling = min(MAX_FPS, maximum) if math.isfinite(maximum) and maximum >= MIN_FPS else MAX_FPS
    start = fps if math.isfinite(fps) and fps >= MIN_FPS else DEFAULT_FPS
    return min(start, ceiling), ceiling


class IdlePoll:
    """Keep a stable slow cadence, including when an animation loops exactly once per poll."""

    def __init__(self) -> None:
        self.deadline = 0.0
        self.probe_at = 0.0

    def delay(self, now: float, period: float, min_period: float, changed: bool) -> float:
        # After an extra sample, return to the original deadline. Adding a whole period
        # after that sample would make e.g. the seconds on a clock drift or skip.
        if now >= self.deadline:
            self.deadline = now + period
        if changed:
            # Sample at live speed first. If a slower animation repeats that
            # frame, allow an off-phase probe before the original idle deadline.
            self.probe_at = now
            return min_period
        remaining = max(min_period, self.deadline - now)
        # Sample off phase occasionally even if the last pair of pictures matched.
        # Keep the gap short enough to detect motion, respecting a slow page's limit.
        probe = max(min_period, min(0.29, period * 0.6))
        if now >= self.probe_at and probe + min_period <= remaining:
            self.probe_at = now + 2.0
            return probe
        return remaining


class AdaptiveFPS:
    """Delay-based AIMD for one visible animation. Only the sender writes, the render loop reads fps."""

    def __init__(self, base: float, ceiling: float, *, pipelined: bool = False) -> None:
        self.fps = base
        self.ceiling = ceiling
        self.pipelined = pipelined
        self.floor = min(base, 1.0)
        self._costs: list[float] = []
        self._replaced = 0

    def _target(self, fps: float) -> float:
        # Below 4 fps a whole step costs over 25% of the rate. Keep tenths for
        # slow adjustments and whole steps when entering or leaving faster rates.
        scale = 10 if max(self.fps, fps) < 4 else 1
        return math.floor(fps * scale) / scale

    def back_off(self) -> None:
        self.fps = max(self.floor, self._target(self.fps * 0.8))
        self._costs.clear()
        self._replaced = 0

    def observe(self, render_s: float, send_s: float, replaced: bool) -> None:
        # Capture and transmission overlap. Count all replacements during one stall as one event.
        self._costs.append(max(render_s, send_s))
        self._replaced += replaced
        if self._replaced >= 2:
            self.back_off()
            return
        if len(self._costs) < 12:
            return
        # A one-frame queue with backpressure can absorb short paint/USB jitter.
        # Aim slightly above sustained throughput in that mode to keep both
        # stages occupied. Replacements and failures still back off immediately.
        cost = sorted(self._costs)[5 if self.pipelined else 8]
        if cost * self.fps > (1.40 if self.pipelined else 0.98):
            self.back_off()
            return
        if not self._replaced and cost > 0:
            target = 1.18 if self.pipelined else 0.85
            capacity = self._target(min(self.fps + (4 if self.pipelined else 2), target / cost))
            if capacity > self.fps:
                self.fps = min(self.ceiling, capacity)
        self._costs.clear()
        self._replaced = 0
