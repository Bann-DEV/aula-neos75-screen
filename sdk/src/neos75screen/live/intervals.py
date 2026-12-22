"""Wall-clock interval schedules for persistent timers, independent of rendering."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class Stage:
    phase: str
    label: str
    ms: int


def advance(stages: Sequence[Stage], index: int, end_ms: float, now_ms: float, *,
            repeat: bool) -> tuple[int, float | None, Counter[str]]:
    """Return the current index, deadline and counts of elapsed phases.

    A non-repeating timer stops at its current deadline. Repeating schedules
    skip whole cycles after sleep without replaying every missed tick.
    """
    if not 0 <= index < len(stages) or any(not isinstance(s.ms, int) or s.ms <= 0 for s in stages):
        raise ValueError("计时阶段或时长无效")
    if not isfinite(now_ms) or not isfinite(end_ms):
        raise ValueError("计时时间无效")
    completed = Counter()
    if now_ms < end_ms:
        return index, end_ms, completed
    completed[stages[index].phase] += 1
    if not repeat:
        return index, None, completed

    cycles, elapsed = divmod(now_ms - end_ms, sum(s.ms for s in stages))
    if cycles:
        for stage in stages:
            completed[stage.phase] += int(cycles)
    index = (index + 1) % len(stages)
    while elapsed >= stages[index].ms:
        elapsed -= stages[index].ms
        completed[stages[index].phase] += 1
        index = (index + 1) % len(stages)
    return index, now_ms + (stages[index].ms - elapsed), completed
