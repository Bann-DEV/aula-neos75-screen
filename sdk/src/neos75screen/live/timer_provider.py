"""Background persisted focus/break countdown provider (`timer`).

Keeps countdown state running accurately across screen page switches, desktop sleep/wake,
and service restarts. Defaults to `ready` (`待开始`) and never auto-starts simply from
opening the page. Wakes precisely at stage completion via `ProviderManager`'s scheduler
with 0% idle CPU.
"""
from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._provider_util import (
    clamp_int as _clamp_int,
    finite_float as _finite_float,
    parse_bool,
    parse_int,
    read_json_file,
    remove_file_quiet,
    write_json_atomic,
)
from .capabilities import CapabilityOfflineError, FeedProvider
from .feeds import FeedHub

STORAGE_VERSION = 1
STORAGE_FILENAME = "timer_state.json"

DEFAULT_WORK = 25
DEFAULT_BREAK = 5
DEFAULT_LONG = 15
DEFAULT_ROUNDS = 4

MIN_MINUTES = 1
MAX_MINUTES = 90
MIN_ROUNDS = 1
MAX_ROUNDS = 8
MINUTE_MS = 60_000

VALID_STATES = frozenset({"ready", "running", "paused", "finished"})


@dataclass(frozen=True)
class _Stage:
    phase: str
    label: str
    ms: int


def _build_stages(work: int, short_break: int, long_break: int, rounds: int) -> list[_Stage]:
    stages: list[_Stage] = []
    for i in range(rounds):
        stages.append(_Stage("work", "专注", work * MINUTE_MS))
        stages.append(_Stage("long", "长休", long_break * MINUTE_MS) if i + 1 == rounds else _Stage("break", "短休", short_break * MINUTE_MS))
    return stages


class TimerProvider(FeedProvider):
    """Stateful background Pomodoro / focus countdown provider (`timer`)."""

    name = "timer"
    title = "专注计时"
    description = "后台持久化专注与休息倒计时，切页或重启后自动续接。"
    topic_prefix = "timer"
    exact_topic = True
    opt_in = False
    privacy_sensitive = False

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        on_status_link: Callable[[dict[str, Any] | None], None] | None = None,
        cycle_scoped: bool = False,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log, cycle_scoped=cycle_scoped)
        self._now = now
        self._wall = wall
        self._on_status_link = on_status_link
        self._io_lock = threading.Lock()
        self._status_linked = False
        self._status_linked_ttl = 0.0
        self._pending_disk_restore = bool(cycle_scoped)

        self._timer_state = "ready"
        self._stage_index = 0
        self._total_ms = DEFAULT_WORK * MINUTE_MS
        self._remaining_ms = DEFAULT_WORK * MINUTE_MS
        self._end_wall_ms: float | None = None
        self._completed_rounds = 0

        if cycle_scoped:
            with self._lock:
                self._state = "idle" if self._is_enabled_locked() else "disabled"
            return

        loaded = self._load_from_disk()
        changed = False
        with self._lock:
            if loaded is not None:
                self._apply_loaded_locked(loaded)
                changed = self._advance_if_due_locked(self._wall() * 1000.0)
            enabled = self._is_enabled_locked()
            self._state = "ready" if enabled else "disabled"
            payload = self._payload_locked(self._wall() * 1000.0) if enabled else None
            link_action = self._compute_status_link_locked(payload)
        self._commit(persist=changed, payload=payload if enabled else None, link_action=link_action, notify=False)

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "work": DEFAULT_WORK,
            "break": DEFAULT_BREAK,
            "long": DEFAULT_LONG,
            "rounds": DEFAULT_ROUNDS,
            "auto_advance": False,
            "link_status": False,
        }

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        for key in ("auto_advance", "link_status"):
            cfg[key] = parse_bool(raw, key, cfg[key])
        for key in ("work", "break", "long"):
            cfg[key] = parse_int(raw, key, cfg[key], lo=MIN_MINUTES, hi=MAX_MINUTES)
        cfg["rounds"] = parse_int(raw, "rounds", cfg["rounds"], lo=MIN_ROUNDS, hi=MAX_ROUNDS)
        return cfg

    def apply_page_options(self, options: Mapping[str, str]) -> None:
        if not self.enabled or not self.in_cycle or not options:
            return
        relevant = {
            k: options[k]
            for k in ("work", "break", "long", "rounds")
            if k in options and options[k] not in ("", None)
        }
        relevant.update({k: options[k] for k in ("auto_advance", "auto", "link_status") if k in options and options[k] is not None})
        if relevant:
            self.invoke("configure", relevant)

    def _is_online_locked(self) -> bool:
        return self._is_enabled_locked() and self._in_cycle_locked()

    def _stages_locked(self) -> list[_Stage]:
        return _build_stages(
            int(self._config.get("work", DEFAULT_WORK)),
            int(self._config.get("break", DEFAULT_BREAK)),
            int(self._config.get("long", DEFAULT_LONG)),
            int(self._config.get("rounds", DEFAULT_ROUNDS)),
        )

    def _store_path(self) -> Path | None:
        return (self.cache_root / STORAGE_FILENAME) if self.cache_root is not None else None

    def _delete_store_file(self) -> None:
        path = self._store_path()
        if path is not None:
            with self._io_lock:
                remove_file_quiet(path)

    def _set_stage_ready_locked(self, index: int, stages: list[_Stage]) -> None:
        self._stage_index = index
        self._total_ms = self._remaining_ms = stages[index].ms
        self._end_wall_ms = None
        self._timer_state = "ready"

    def _reset_session_locked(self) -> None:
        self._set_stage_ready_locked(0, self._stages_locked())
        self._completed_rounds = 0

    def _load_from_disk(self) -> dict[str, Any] | None:
        doc = read_json_file(self._store_path(), log=self.log, label="timer")
        return dict(doc) if isinstance(doc, Mapping) else None

    def _apply_loaded_locked(self, doc: Mapping[str, Any]) -> None:
        snap = doc.get("config_snapshot")
        if isinstance(snap, Mapping):
            for key, default in (("work", DEFAULT_WORK), ("break", DEFAULT_BREAK), ("long", DEFAULT_LONG)):
                self._config[key] = _clamp_int(snap.get(key), default, MIN_MINUTES, MAX_MINUTES)
            self._config["rounds"] = _clamp_int(snap.get("rounds"), DEFAULT_ROUNDS, MIN_ROUNDS, MAX_ROUNDS)
            for bkey in ("auto_advance", "link_status"):
                if isinstance(snap.get(bkey), bool):
                    self._config[bkey] = snap[bkey]

        stages = self._stages_locked()
        raw_state = doc.get("state")
        state = raw_state if isinstance(raw_state, str) and raw_state in VALID_STATES else "ready"
        stage_index = _clamp_int(doc.get("stage_index"), 0, 0, len(stages) - 1)
        max_ms = MAX_MINUTES * MINUTE_MS
        total_raw = _finite_float(doc.get("total_ms"))
        total_ms = max(1000, min(max_ms, int(round(total_raw)) if total_raw is not None and total_raw >= 1000 else stages[stage_index].ms))
        rem_raw = _finite_float(doc.get("remaining_ms"))
        remaining_ms = max(0, min(max_ms, int(round(rem_raw)) if rem_raw is not None and rem_raw >= 0 else total_ms))
        end_wall_ms = _finite_float(doc.get("end_wall_ms"))
        comp_raw = doc.get("completed_rounds")
        completed_rounds = max(0, comp_raw) if not isinstance(comp_raw, bool) and isinstance(comp_raw, int) else 0

        if state == "running" and end_wall_ms is None:
            state = "paused" if remaining_ms > 0 else "finished"
        if state == "finished":
            remaining_ms, end_wall_ms = 0, None
        elif state in ("ready", "paused"):
            end_wall_ms = None

        self._timer_state, self._stage_index = state, stage_index
        self._total_ms, self._remaining_ms = total_ms, remaining_ms
        self._end_wall_ms, self._completed_rounds = end_wall_ms, completed_rounds

    def _persist_current(self) -> None:
        path = self._store_path()
        if path is None:
            return
        with self._io_lock:
            with self._lock:
                doc = {
                    "v": STORAGE_VERSION,
                    "state": self._timer_state,
                    "stage_index": self._stage_index,
                    "total_ms": self._total_ms,
                    "remaining_ms": self._remaining_ms,
                    "end_wall_ms": self._end_wall_ms,
                    "completed_rounds": self._completed_rounds,
                    "config_snapshot": {
                        k: (bool(self._config[k]) if k in ("auto_advance", "link_status") else int(self._config[k]))
                        for k in ("work", "break", "long", "rounds", "auto_advance", "link_status")
                    },
                }
            write_json_atomic(path, doc, prefix=".timer_state.", log=self.log, label="timer")

    def _advance_if_due_locked(self, now_wall_ms: float) -> bool:
        if self._timer_state != "running" or self._end_wall_ms is None:
            return False
        if self._end_wall_ms > now_wall_ms:
            self._remaining_ms = max(0, int(round(self._end_wall_ms - now_wall_ms)))
            return False

        stages = self._stages_locked()
        if stages[self._stage_index].phase == "work":
            self._completed_rounds += 1
        if not bool(self._config.get("auto_advance", False)):
            self._timer_state, self._remaining_ms, self._end_wall_ms = "finished", 0, None
            return True

        # Auto-advance through elapsed stages in O(rounds).
        rounds, cycle_ms = int(self._config["rounds"]), sum(s.ms for s in stages)
        cur_end = float(self._end_wall_ms)
        idx = (self._stage_index + 1) % len(stages)
        if cycle_ms > 0 and now_wall_ms - cur_end >= cycle_ms:
            full_cycles = int((now_wall_ms - cur_end) // cycle_ms)
            cur_end += full_cycles * cycle_ms
            self._completed_rounds += full_cycles * rounds
        while cur_end + stages[idx].ms <= now_wall_ms:
            if stages[idx].phase == "work":
                self._completed_rounds += 1
            cur_end += stages[idx].ms
            idx = (idx + 1) % len(stages)

        stage = stages[idx]
        self._stage_index, self._total_ms = idx, stage.ms
        self._end_wall_ms = cur_end + stage.ms
        self._remaining_ms = max(1, int(round(self._end_wall_ms - now_wall_ms)))
        self._timer_state = "running"
        return True

    def _payload_locked(self, now_wall_ms: float) -> dict[str, Any]:
        stages = self._stages_locked()
        idx = max(0, min(self._stage_index, len(stages) - 1))
        stage = stages[idx]
        if self._timer_state == "running" and self._end_wall_ms is not None:
            rem, end_at = max(0, int(round(self._end_wall_ms - now_wall_ms))), int(round(self._end_wall_ms))
        else:
            rem, end_at = (0 if self._timer_state == "finished" else max(0, int(self._remaining_ms))), None
        return {
            "state": self._timer_state,
            "stage_index": idx,
            "phase": stage.phase,
            "focusing": self._timer_state == "running" and stage.phase == "work",
            "phase_label": stage.label,
            "round": (idx // 2) + 1,
            "rounds": int(self._config["rounds"]),
            "total_ms": int(self._total_ms),
            "remaining_ms": rem,
            "end_at_ms": end_at,
            "work": int(self._config["work"]),
            "break": int(self._config["break"]),
            "long": int(self._config["long"]),
            "auto_advance": bool(self._config["auto_advance"]),
            "completed_rounds": int(self._completed_rounds),
        }

    def _compute_status_link_locked(self, payload: Mapping[str, Any] | None) -> tuple[bool, dict[str, Any] | None]:
        if (
            self._is_online_locked()
            and bool(self._config.get("link_status", False))
            and payload is not None
            and payload["state"] == "running"
            and payload["phase"] == "work"
        ):
            ttl = max(5.0, min(86400.0, (float(payload["remaining_ms"]) / 1000.0) + 30.0))
            if not self._status_linked or abs(ttl - self._status_linked_ttl) >= 15.0:
                self._status_linked, self._status_linked_ttl = True, ttl
                return True, {"mode": "focus", "sub": "专注计时中", "ttl": round(ttl, 1)}
            return False, None
        if self._status_linked:
            self._status_linked, self._status_linked_ttl = False, 0.0
            return True, None
        return False, None

    def _emit_status_link(self, action: tuple[bool, dict[str, Any] | None]) -> None:
        should_emit, payload = action
        if should_emit and self._on_status_link is not None:
            try:
                self._on_status_link(copy.deepcopy(payload) if payload is not None else None)
            except Exception as exc:  # noqa: BLE001
                self.log(f"timer status link failed: {exc!r}")

    def _commit(
        self,
        *,
        persist: bool = False,
        delete_store: bool = False,
        payload: dict[str, Any] | None = None,
        clear_state: str | None = None,
        link_action: tuple[bool, dict[str, Any] | None] = (False, None),
        notify: bool = True,
    ) -> None:
        if delete_store:
            self._delete_store_file()
        elif persist:
            self._persist_current()
        if clear_state is not None:
            self.hub.clear_provider(self.topic_prefix, state=clear_state)
        elif payload is not None:
            self.hub.publish_provider(self.topic_prefix, payload, state="ready")
        self._emit_status_link(link_action)
        if notify:
            self._notify_schedule()

    # --- FeedProvider lifecycle & scheduler ------------------------------------------------------

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        now_wall_ms = self._wall() * 1000.0
        persist = delete_store = False
        clear_state: str | None = None
        payload: dict[str, Any] | None = None

        with self._lock:
            prev_cfg = dict(self._config)
            self._config = dict(validated)
            enabled, online = self._is_enabled_locked(), self._is_online_locked()
            self._error = None

            stages = self._stages_locked()
            if self._stage_index >= len(stages):
                self._stage_index = 0
                if self._timer_state in ("ready", "finished"):
                    self._set_stage_ready_locked(0, stages)
                    persist = online

            if online:
                if self._timer_state == "running":
                    persist = self._advance_if_due_locked(now_wall_ms) or persist
                elif self._timer_state == "ready" and any(prev_cfg.get(k) != self._config.get(k) for k in ("work", "break", "long", "rounds")):
                    self._total_ms = self._remaining_ms = stages[self._stage_index].ms
                    persist = True
                if prev_cfg != self._config and (p := self._store_path()) is not None and p.is_file():
                    persist = True
            elif self._timer_state == "ready":
                self._total_ms = self._remaining_ms = stages[self._stage_index].ms

            if not enabled:
                self._active_keys, self._cycle_keys = set(), set()
                self._reset_session_locked()
                self._pending_disk_restore = False
                self._state, clear_state, delete_store = "disabled", "disabled", True
            elif not online:
                self._active_keys, self._state, clear_state = set(), "idle", "empty"
            else:
                self._state, payload = "ready", self._payload_locked(now_wall_ms)
            link_action = self._compute_status_link_locked(payload)

        self._commit(persist=persist, delete_store=delete_store, payload=payload, clear_state=clear_state, link_action=link_action)

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        now_wall_ms = self._wall() * 1000.0
        matched = self._matched_keys(cycle_keys)
        delete_store = persist = killed_active = False
        clear_state: str | None = None
        payload: dict[str, Any] | None = None

        with self._lock:
            enabled, was_online = self._is_enabled_locked(), self._is_online_locked()
            self._cycle_enforced = True
            if not enabled or not matched:
                killed_active = enabled and (
                    self._timer_state != "ready" or self._stage_index != 0 or self._completed_rounds != 0 or self._status_linked
                )
                self._cycle_keys, self._active_keys, self._pending_disk_restore = set(), set(), False
                self._reset_session_locked()
                self._error = None
                self._state = "idle" if enabled else "disabled"
                clear_state = "empty" if enabled else "disabled"
                delete_store = True
                link_action = self._compute_status_link_locked(None)
            else:
                self._cycle_keys = matched
                should_restore, self._pending_disk_restore = self._pending_disk_restore, False
                if should_restore:
                    loaded = self._load_from_disk()
                    if loaded is not None:
                        self._apply_loaded_locked(loaded)
                        persist = self._advance_if_due_locked(now_wall_ms)
                    else:
                        self._reset_session_locked()
                elif not was_online:
                    self._reset_session_locked()
                else:
                    persist = self._advance_if_due_locked(now_wall_ms)
                self._state = "ready"
                payload = self._payload_locked(now_wall_ms)
                link_action = self._compute_status_link_locked(payload)

        self._commit(persist=persist, delete_store=delete_store, payload=payload, clear_state=clear_state, link_action=link_action)
        if killed_active:
            self.log("timer: page removed from knob cycle; stopped and cleared background session")

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        now_wall_ms = self._wall() * 1000.0
        changed = False
        payload: dict[str, Any] | None = None
        link_action: tuple[bool, dict[str, Any] | None] = (False, None)
        with self._lock:
            enabled, _, _ = self._sync_active_locked(active_keys)
            if not enabled or not self._is_online_locked():
                if enabled:
                    self._state = "idle"
                return
            changed = self._advance_if_due_locked(now_wall_ms)
            self._state = "ready"
            if changed:
                payload = self._payload_locked(now_wall_ms)
                link_action = self._compute_status_link_locked(payload)
        if changed:
            self._commit(persist=True, payload=payload, link_action=link_action)

    def next_wake_at(self) -> float | None:
        with self._lock:
            if not self._is_online_locked() or self._timer_state != "running" or self._end_wall_ms is None:
                return None
            return self._now() + (self._end_wall_ms - self._wall() * 1000.0) / 1000.0

    def on_wake(self) -> None:
        now_wall_ms = self._wall() * 1000.0
        payload: dict[str, Any] | None = None
        link_action: tuple[bool, dict[str, Any] | None] = (False, None)
        with self._lock:
            if not self._is_online_locked():
                return
            changed = self._advance_if_due_locked(now_wall_ms)
            if changed:
                payload = self._payload_locked(now_wall_ms)
                link_action = self._compute_status_link_locked(payload)
        if changed:
            self._commit(persist=True, payload=payload, link_action=link_action)

    def clear(self) -> None:
        now_wall_ms = self._wall() * 1000.0
        with self._lock:
            self._reset_session_locked()
            self._pending_disk_restore, self._error = False, None
            enabled, online = self._is_enabled_locked(), self._is_online_locked()
            self._state = ("ready" if online else "idle") if enabled else "disabled"
            payload = self._payload_locked(now_wall_ms) if online else None
            link_action = self._compute_status_link_locked(payload)
        self._commit(
            persist=online, delete_store=not online, payload=payload,
            clear_state=None if online else ("empty" if enabled else "disabled"),
            link_action=link_action,
        )

    def status(self) -> dict[str, Any]:
        now_wall_ms = self._wall() * 1000.0
        changed = False
        payload: dict[str, Any] | None = None
        link_action: tuple[bool, dict[str, Any] | None] = (False, None)
        with self._lock:
            if self._is_online_locked():
                changed = self._advance_if_due_locked(now_wall_ms)
                payload = self._payload_locked(now_wall_ms)
                if changed:
                    link_action = self._compute_status_link_locked(payload)
            base = super().status()
        if changed:
            self._commit(persist=True, payload=payload, link_action=link_action)
        if payload is not None:
            base["timer"] = payload
        return base

    # --- Actions ---------------------------------------------------------------------------------

    def _start_locked(self, now_wall_ms: float, stages: list[_Stage]) -> None:
        if self._timer_state == "finished":
            self._set_stage_ready_locked((self._stage_index + 1) % len(stages), stages)
        if self._timer_state in ("ready", "paused"):
            self._remaining_ms = max(1000, int(self._remaining_ms))
            self._end_wall_ms = now_wall_ms + self._remaining_ms
            self._timer_state = "running"

    def _pause_locked(self, now_wall_ms: float) -> None:
        if self._timer_state == "running":
            self._remaining_ms = max(0, int(round((self._end_wall_ms or now_wall_ms) - now_wall_ms)))
            self._end_wall_ms = None
            self._timer_state = "paused"

    @staticmethod
    def _coerce_bool_flag(raw: Any) -> bool | None:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return None

    def invoke(self, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(action, str) or not action.strip():
            raise ValueError("action 必须是非空字符串")
        if params is not None and not isinstance(params, Mapping):
            raise ValueError("params 必须是对象")
        act, p = action.strip().lower(), dict(params or {})
        now_wall_ms = self._wall() * 1000.0

        with self._lock:
            if self._cycle_enforced and not self._cycle_keys and act != "clear":
                raise CapabilityOfflineError("专注计时页面未在旋钮循环中，已处于离线状态")
            self._advance_if_due_locked(now_wall_ms)
            stages = self._stages_locked()

            if act in ("toggle", "primary"):
                self._pause_locked(now_wall_ms) if self._timer_state == "running" else self._start_locked(now_wall_ms, stages)
            elif act == "start":
                self._start_locked(now_wall_ms, stages)
            elif act == "pause":
                self._pause_locked(now_wall_ms)
            elif act in ("reset", "secondary", "clear"):
                if act == "clear" or bool(p.get("all")) or (self._timer_state == "ready" and self._stage_index > 0):
                    self._stage_index, self._completed_rounds = 0, 0
                self._set_stage_ready_locked(self._stage_index, stages)
            elif act in ("skip", "next_stage", "up"):
                self._set_stage_ready_locked((self._stage_index + 1) % len(stages), stages)
            elif act in ("inc", "next", "right", "dec", "prev", "left"):
                if self._timer_state != "finished":
                    sign = 1 if act in ("inc", "next", "right") else -1
                    running = self._timer_state == "running"
                    raw_min = p.get("minutes")
                    if raw_min is not None:
                        val = _finite_float(raw_min)
                        if val is None or val <= 0:
                            raise ValueError("minutes 必须是正数")
                        step_ms = int(round(val * MINUTE_MS))
                    else:
                        step_ms = (1 if running else 5) * MINUTE_MS
                    cur_left = max(0, int(round((self._end_wall_ms or now_wall_ms) - now_wall_ms))) if running else int(self._remaining_ms)
                    next_left = max(MIN_MINUTES * MINUTE_MS, min(MAX_MINUTES * MINUTE_MS, cur_left + sign * step_ms))
                    self._total_ms = next_left if self._timer_state == "ready" else max(next_left, self._total_ms + (next_left - cur_left))
                    self._remaining_ms = next_left
                    if running:
                        self._end_wall_ms = now_wall_ms + next_left
            elif act == "configure":
                for key in ("work", "break", "long"):
                    if key in p and p[key] not in ("", None):
                        self._config[key] = _clamp_int(p[key], int(self._config[key]), MIN_MINUTES, MAX_MINUTES)
                if "rounds" in p and p["rounds"] not in ("", None):
                    self._config["rounds"] = _clamp_int(p["rounds"], int(self._config["rounds"]), MIN_ROUNDS, MAX_ROUNDS)
                for cfg_key, param_keys in (("auto_advance", ("auto_advance", "auto")), ("link_status", ("link_status",))):
                    for pk in param_keys:
                        if pk in p and (parsed_b := self._coerce_bool_flag(p[pk])) is not None:
                            self._config[cfg_key] = parsed_b
                            break
                new_stages = self._stages_locked()
                if self._stage_index >= len(new_stages):
                    self._stage_index = 0
                if self._timer_state == "ready":
                    self._set_stage_ready_locked(self._stage_index, new_stages)
            else:
                raise ValueError(f"{self.name} 不支持动作 {action!r}")

            online, enabled = self._is_online_locked(), self._is_enabled_locked()
            payload = self._payload_locked(now_wall_ms)
            link_action = self._compute_status_link_locked(payload if online else None)

        self._commit(
            persist=online, delete_store=not online, payload=payload if online else None,
            clear_state=None if online else ("empty" if enabled else "disabled"),
            link_action=link_action,
        )
        return payload


def apply(ctx):
    return ctx.create(TimerProvider, persistent=True, cycle_scoped=True, on_status_link=ctx.status_link)
