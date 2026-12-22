"""Universal persisted state store provider (`state:<ns>`) with background rules.

Allows built-in and custom HTML pages to persist structured JSON state across page switches
and service restarts, mutate state via standard `invoke()` actions or HTTP/CLI APIs, and
declare zero-Python background rules (`daily_reset` at local midnight and `countdown` expiry)
executed by `ProviderManager`'s background wake scheduler.
"""
from __future__ import annotations

import copy
import json
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ._provider_util import (
    finite_float as _finite_float,
    read_json_file,
    remove_file_quiet,
    validate_json_value,
    write_json_atomic,
)
from .capabilities import MAX_NAMESPACE_BYTES, CapabilityOfflineError, FeedProvider, StateError
from .feeds import CHANNEL_SLUG_RE, FeedHub

STORAGE_VERSION = 1
STORAGE_FILENAME = "widget_state.json"

MAX_NAMESPACES = 32
MAX_STATE_DEPTH = 6
MAX_DAILY_RESET_FIELDS = 32
MAX_COUNTDOWN_S = 86400.0 * 30.0

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ALLOWED_RULE_KEYS = frozenset({"daily_reset", "last_day", "reset_values", "countdown"})
_ALLOWED_COUNTDOWN_KEYS = frozenset({"end_at", "duration_s", "on_expire"})


class StatePayloadTooLarge(StateError):
    status: int = 413


class StateLimitReached(StateError):
    status: int = 409


class StateOfflineError(StateError, CapabilityOfflineError):
    status: int = 409


def normalize_namespace(raw: object) -> str:
    """Validate and normalize a state namespace slug (`water` or `state:water` -> `water`)."""
    if not isinstance(raw, str):
        raise StateError("状态命名空间必须是字符串")
    text = raw.strip().lower()
    if text.startswith("state:"):
        text = text[len("state:"):]
    if not text or not CHANNEL_SLUG_RE.match(text):
        raise StateError(f"状态命名空间名称无效：{raw!r}（仅支持小写字母、数字、下划线和连字符，最多 32 字符）")
    return text


def _validate_json_value(obj: object, limit: int = MAX_STATE_DEPTH) -> None:
    validate_json_value(
        obj,
        max_depth=limit,
        error_cls=StateError,
        depth_msg=f"状态嵌套层级超过上限（最多 {limit} 层）",
        non_finite_msg="状态数值必须是有限数字",
        key_msg="状态对象的键必须是字符串",
        type_msg="不支持的状态数据类型",
    )


def _validate_number(value: object, field_name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise StateError(f"{field_name} 必须是有限数字")
    return value


def _validate_field_name(p: Mapping[str, Any], default: str) -> str:
    name = p.get("field", default)
    if not isinstance(name, str) or not name.strip():
        raise StateError("field 必须是非空字符串")
    return name.strip()


def _validate_data(raw: object) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise StateError("状态 data 必须是 JSON 对象")
    data = copy.deepcopy(dict(raw))
    _validate_json_value(data, MAX_STATE_DEPTH)
    return data


def _validate_duration(raw: object, field_name: str) -> float:
    dur = float(_validate_number(raw, field_name))
    if dur <= 0.0 or dur > MAX_COUNTDOWN_S:
        raise StateError(f"{field_name} 必须在 0–{int(MAX_COUNTDOWN_S)} 秒之间")
    return round(dur, 3)


def _validate_rules(raw: object, *, today_str: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise StateError("状态 rules 必须是 JSON 对象")
    unknown = sorted(str(k) for k in raw if k not in _ALLOWED_RULE_KEYS)
    if unknown:
        raise StateError(f"不支持的规则字段：{', '.join(unknown)}")
    rules: dict[str, Any] = {}

    if (fields := raw.get("daily_reset")) is not None:
        if not isinstance(fields, list) or not all(isinstance(f, str) and f.strip() for f in fields):
            raise StateError("rules.daily_reset 必须是非空字符串数组")
        cleaned = list(dict.fromkeys(f.strip() for f in fields))
        if len(cleaned) > MAX_DAILY_RESET_FIELDS:
            raise StateError(f"rules.daily_reset 最多包含 {MAX_DAILY_RESET_FIELDS} 个字段")
        if cleaned:
            rules["daily_reset"] = cleaned

    if (day := raw.get("last_day")) is not None:
        if not isinstance(day, str) or not _DAY_RE.match(day.strip()):
            raise StateError("rules.last_day 必须是 YYYY-MM-DD 格式")
        rules["last_day"] = day.strip()
    elif rules.get("daily_reset"):
        rules["last_day"] = today_str

    if (rv := raw.get("reset_values")) is not None:
        if not isinstance(rv, Mapping):
            raise StateError("rules.reset_values 必须是对象")
        rv_copy = copy.deepcopy(dict(rv))
        _validate_json_value(rv_copy, MAX_STATE_DEPTH - 1)
        if rv_copy:
            rules["reset_values"] = rv_copy

    if (cd := raw.get("countdown")) is not None:
        if not isinstance(cd, Mapping):
            raise StateError("rules.countdown 必须是对象")
        cd_unknown = sorted(str(k) for k in cd if k not in _ALLOWED_COUNTDOWN_KEYS)
        if cd_unknown:
            raise StateError(f"rules.countdown 不支持的字段：{', '.join(cd_unknown)}")
        if "end_at" not in cd:
            raise StateError("rules.countdown 缺少 end_at")
        cleaned_cd: dict[str, Any] = {"end_at": round(float(_validate_number(cd["end_at"], "rules.countdown.end_at")), 3)}
        if cd.get("duration_s") is not None:
            cleaned_cd["duration_s"] = _validate_duration(cd["duration_s"], "rules.countdown.duration_s")
        if (on_exp := cd.get("on_expire")) is not None:
            if not isinstance(on_exp, Mapping):
                raise StateError("rules.countdown.on_expire 必须是对象")
            exp_copy = copy.deepcopy(dict(on_exp))
            _validate_json_value(exp_copy, MAX_STATE_DEPTH - 2)
            cleaned_cd["on_expire"] = exp_copy
        rules["countdown"] = cleaned_cd

    return rules


def _check_entry_size(data: Mapping[str, Any], rules: Mapping[str, Any]) -> None:
    raw = json.dumps({"data": data, "rules": rules}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_NAMESPACE_BYTES:
        raise StatePayloadTooLarge(f"状态数据过大（单命名空间上限 {MAX_NAMESPACE_BYTES} 字节）")


def _zero_value_for(current: Any) -> Any:
    for typ, zero in ((bool, False), (int, 0), (float, 0.0), (str, ""), (list, []), (dict, {})):
        if isinstance(current, typ):
            return copy.copy(zero)
    return None


def _reset_fields(
    data: dict[str, Any],
    keys: list[str],
    reset_values: Mapping[str, Any],
    custom_values: Mapping[str, Any] = (),  # type: ignore[assignment]
) -> None:
    custom = custom_values if isinstance(custom_values, Mapping) else {}
    for key in keys:
        if key in custom:
            data[key] = copy.deepcopy(custom[key])
        elif key in reset_values:
            data[key] = copy.deepcopy(reset_values[key])
        elif key in data:
            data[key] = _zero_value_for(data[key])


def _state_response(ns: str, entry: Mapping[str, Any] | None, **extra: Any) -> dict[str, Any]:
    if entry is None:
        return {"namespace": ns, "exists": False, **extra, "data": {}, "rules": {}, "updated_at": None}
    return {
        "namespace": ns,
        "exists": True,
        **extra,
        "data": entry["data"],
        "rules": entry["rules"],
        "updated_at": entry["updated_at"],
    }


class StateStoreProvider(FeedProvider):
    """Universal persisted state store (`state:<ns>`) with declarative background rules."""

    name = "state"
    title = "页面持久状态"
    description = "为内置和自定义页面提供跨重启持久化的后台状态存储与定时规则。"
    topic_prefix = "state"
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
        localtime: Callable[[float], time.struct_time] = time.localtime,
        cycle_scoped: bool = False,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log, cycle_scoped=cycle_scoped)
        self._now = now
        self._wall = wall
        self._localtime = localtime
        self._io_lock = threading.Lock()
        self._save_at: float | None = None
        self._namespaces: dict[str, dict[str, Any]] = {}

        loaded = self._load_from_disk()
        if cycle_scoped:
            with self._lock:
                self._namespaces = loaded
                self._state = "idle" if self._is_enabled_locked() else "disabled"
            return

        with self._lock:
            self._namespaces = loaded
            changed = self._apply_due_rules_locked(self._wall())
            enabled = self._is_enabled_locked()
            self._state = ("ready" if self._namespaces else "empty") if enabled else "disabled"
            snapshot = copy.deepcopy(self._namespaces) if enabled else {}
        self._flush_updates(persist=bool(changed), snapshots=snapshot, notify=False)

    def _is_ns_in_cycle_locked(self, ns: str) -> bool:
        return (not self._cycle_enforced) or (f"state:{ns}" in self._cycle_keys)

    def _recompute_state_locked(self) -> None:
        if not self._is_enabled_locked():
            self._state = "disabled"
        elif self._cycle_enforced:
            if not self._cycle_keys:
                self._state = "idle"
            else:
                self._state = "ready" if any(f"state:{ns}" in self._cycle_keys for ns in self._namespaces) else "empty"
        else:
            self._state = "ready" if self._namespaces else "empty"

    def matches(self, source_key: str) -> bool:
        return isinstance(source_key, str) and source_key.startswith("state:") and len(source_key) > len("state:")

    def _today_str(self, now_wall: float) -> str:
        lt = self._localtime(now_wall)
        return f"{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}"

    def _seconds_until_next_midnight(self, now_wall: float) -> float:
        if self._localtime is time.localtime:
            try:
                tomorrow = datetime.fromtimestamp(now_wall).date() + timedelta(days=1)
                delta = datetime(tomorrow.year, tomorrow.month, tomorrow.day).timestamp() - now_wall
                if delta > 0.0:
                    return delta + 0.05
            except (OverflowError, OSError, ValueError):
                pass
        lt = self._localtime(now_wall)
        return max(1.0, 86400.0 - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec) + 0.05)

    def _store_path(self) -> Path | None:
        return (self.cache_root / STORAGE_FILENAME) if self.cache_root is not None else None

    def _load_from_disk(self) -> dict[str, dict[str, Any]]:
        doc = read_json_file(self._store_path(), log=self.log, label="state store")
        raw_map = doc.get("namespaces") if isinstance(doc, Mapping) else None
        if not isinstance(raw_map, Mapping):
            return {}
        today = self._today_str(self._wall())
        out: dict[str, dict[str, Any]] = {}
        for raw_ns, raw_entry in raw_map.items():
            if len(out) >= MAX_NAMESPACES:
                break
            if not isinstance(raw_entry, Mapping):
                continue
            try:
                ns = normalize_namespace(raw_ns)
                data = _validate_data(raw_entry.get("data", {}))
                rules = _validate_rules(raw_entry.get("rules"), today_str=today)
                _check_entry_size(data, rules)
            except StateError:
                continue
            updated = _finite_float(raw_entry.get("updated_at"), self._wall())
            assert updated is not None
            out[ns] = {"data": data, "rules": rules, "updated_at": round(updated, 3)}
        return out

    def _persist_current(self) -> None:
        path = self._store_path()
        if path is None:
            return
        with self._io_lock:
            with self._lock:
                self._save_at = None
                snapshot = copy.deepcopy(self._namespaces)
            if not snapshot:
                remove_file_quiet(path)
                return
            write_json_atomic(
                path, {"v": STORAGE_VERSION, "namespaces": snapshot},
                prefix=".widget_state.", log=self.log, label="state store",
            )

    def _publish_namespace(self, ns: str, entry: Mapping[str, Any]) -> None:
        self.hub.publish_provider(
            f"state:{ns}",
            {"data": copy.deepcopy(entry["data"]), "rules": copy.deepcopy(entry["rules"])},
            state="ready",
            updated_at=float(entry.get("updated_at", self._wall())),
        )

    def _flush_updates(
        self,
        *,
        persist: bool = False,
        snapshots: Mapping[str, Mapping[str, Any]] = (),  # type: ignore[assignment]
        notify: bool = True,
    ) -> None:
        if persist:
            self._persist_current()
        if isinstance(snapshots, Mapping):
            for ns, entry in sorted(snapshots.items()):
                self._publish_namespace(ns, entry)
        if notify:
            self._notify_schedule()

    def _apply_due_rules_for_locked(self, ns: str, entry: dict[str, Any], now_wall: float, today_str: str) -> bool:
        rules = entry.get("rules")
        if not isinstance(rules, dict):
            return False
        changed = False

        daily_fields = rules.get("daily_reset")
        if isinstance(daily_fields, list) and daily_fields:
            last_day = rules.get("last_day")
            if not last_day:
                rules["last_day"] = today_str
            elif last_day != today_str:
                rv = rules.get("reset_values") if isinstance(rules.get("reset_values"), Mapping) else {}
                _reset_fields(entry["data"], daily_fields, rv)
                rules["last_day"] = today_str
                changed = True

        countdown = rules.get("countdown")
        if isinstance(countdown, dict) and "end_at" in countdown and now_wall >= float(countdown["end_at"]):
            if isinstance(countdown.get("on_expire"), Mapping):
                entry["data"].update(copy.deepcopy(dict(countdown["on_expire"])))
            rules.pop("countdown", None)
            changed = True

        if changed:
            entry["updated_at"] = round(float(now_wall), 3)
        return changed

    def _apply_due_rules_locked(self, now_wall: float, *, only_in_cycle: bool = True) -> list[str]:
        today_str = self._today_str(now_wall)
        return [
            ns for ns, entry in self._namespaces.items()
            if (not only_in_cycle or self._is_ns_in_cycle_locked(ns))
            and self._apply_due_rules_for_locked(ns, entry, now_wall, today_str)
        ]

    def _commit_namespace(self, ns: str, entry: dict[str, Any], *, defer: bool = False) -> dict[str, Any]:
        if not defer:
            self._persist_current()
        with self._lock:
            publish = self._is_enabled_locked() and self._is_ns_in_cycle_locked(ns)
            self._recompute_state_locked()
            snapshot = copy.deepcopy(entry)
        self._flush_updates(snapshots={ns: snapshot} if publish else {})
        return _state_response(ns, snapshot)

    # --- FeedProvider lifecycle & scheduler ------------------------------------------------------

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        changed: list[str] = []
        with self._lock:
            self._config = dict(validated)
            enabled = self._is_enabled_locked()
            self._error = None
            if not enabled:
                self._active_keys, self._cycle_keys, self._state = set(), set(), "disabled"
                snapshot: dict[str, dict[str, Any]] = {}
            else:
                changed = self._apply_due_rules_locked(self._wall(), only_in_cycle=True)
                self._recompute_state_locked()
                snapshot = {ns: copy.deepcopy(e) for ns, e in self._namespaces.items() if self._is_ns_in_cycle_locked(ns)}
        if not enabled:
            self._flush_pending()
            self.hub.clear_matching(self.matches, state="disabled")
            self._notify_schedule()
        else:
            self._flush_updates(persist=bool(changed), snapshots=snapshot)

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        now_wall = self._wall()
        today_str = self._today_str(now_wall)
        dirty_disk = False
        killed_countdowns: list[str] = []
        to_clear: list[str] = []
        to_publish: dict[str, dict[str, Any]] = {}

        with self._lock:
            enabled, prev_cycle, matched = self._sync_cycle_locked(cycle_keys)
            if not enabled:
                to_clear = [f"state:{ns}" for ns in self._namespaces]
                clear_state = "disabled"
            else:
                clear_state = "empty"
                for ns, entry in self._namespaces.items():
                    topic = f"state:{ns}"
                    if topic not in matched:
                        rules = entry.get("rules")
                        if isinstance(rules, dict) and "countdown" in rules:
                            rules.pop("countdown", None)
                            entry["updated_at"] = round(float(now_wall), 3)
                            killed_countdowns.append(ns)
                            dirty_disk = True
                        to_clear.append(topic)
                    else:
                        if self._apply_due_rules_for_locked(ns, entry, now_wall, today_str):
                            dirty_disk = True
                        to_publish[ns] = copy.deepcopy(entry)
                to_clear.extend(prev_cycle - matched)
                self._recompute_state_locked()

        if dirty_disk:
            self._persist_current()
        elif prev_cycle - matched:
            self._flush_pending()
        for topic in sorted(set(to_clear)):
            self.hub.clear_provider(topic, state=clear_state)
        self._flush_updates(snapshots=to_publish)
        if killed_countdowns:
            self.log(f"state: page removed from knob cycle; killed countdown(s): {', '.join(sorted(killed_countdowns))}")

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        snapshots: dict[str, dict[str, Any]] = {}
        with self._lock:
            enabled, _, _ = self._sync_active_locked(active_keys)
            if not enabled:
                return
            changed = self._apply_due_rules_locked(self._wall(), only_in_cycle=True)
            self._recompute_state_locked()
            snapshots = {ns: copy.deepcopy(self._namespaces[ns]) for ns in changed}
        if changed:
            self._flush_updates(persist=True, snapshots=snapshots)

    def next_wake_at(self) -> float | None:
        with self._lock:
            if not self._is_enabled_locked() or not self._namespaces:
                return None
            now_mono, now_wall = self._now(), self._wall()
            today_str = self._today_str(now_wall)
            earliest = self._save_at
            midnight_candidate: float | None = None
            for ns, entry in self._namespaces.items():
                if not self._is_ns_in_cycle_locked(ns) or not isinstance(rules := entry.get("rules"), Mapping):
                    continue
                if isinstance(cd := rules.get("countdown"), Mapping) and "end_at" in cd:
                    wake = now_mono + (float(cd["end_at"]) - now_wall)
                    earliest = wake if earliest is None or wake < earliest else earliest
                if isinstance(rules.get("daily_reset"), list) and rules["daily_reset"]:
                    if rules.get("last_day") and rules["last_day"] != today_str:
                        wake = now_mono - 1.0
                    else:
                        if midnight_candidate is None:
                            midnight_candidate = now_mono + self._seconds_until_next_midnight(now_wall)
                        wake = midnight_candidate
                    earliest = wake if earliest is None or wake < earliest else earliest
            return earliest

    def on_wake(self) -> None:
        with self._lock:
            if not self._is_enabled_locked():
                return
            save = self._save_at is not None and self._now() >= self._save_at
            changed = self._apply_due_rules_locked(self._wall(), only_in_cycle=True)
            snapshots = {ns: copy.deepcopy(self._namespaces[ns]) for ns in changed}
        if changed or save:
            self._flush_updates(persist=True, snapshots=snapshots)

    def _flush_pending(self) -> None:
        if self._save_at is not None:
            self._persist_current()

    def close(self) -> None:
        self._flush_pending()

    def clear(self) -> None:
        with self._lock:
            existing = list(self._namespaces)
            self._namespaces.clear()
            self._error = None
            enabled = self._is_enabled_locked()
            self._recompute_state_locked()
        self._persist_current()
        self.hub.clear_matching(
            self.matches, state="empty" if enabled else "disabled", default_topics=[f"state:{ns}" for ns in existing],
        )
        self._notify_schedule()

    def status(self) -> dict[str, Any]:
        with self._lock:
            namespaces = sorted(self._namespaces)
            base = super().status()
        base["namespaces"] = namespaces
        base["count"] = len(namespaces)
        return base

    # --- Direct state API (HTTP / CLI / internal) ------------------------------------------------

    def list_namespaces(self) -> list[str]:
        with self._lock:
            return sorted(self._namespaces)

    def get_state(self, namespace: str) -> dict[str, Any]:
        ns = normalize_namespace(namespace)
        changed = False
        snapshot: dict[str, Any] | None = None
        with self._lock:
            entry = self._namespaces.get(ns)
            enabled, in_cycle = self._is_enabled_locked(), self._is_ns_in_cycle_locked(ns)
            if entry is not None:
                if in_cycle:
                    now_wall = self._wall()
                    changed = self._apply_due_rules_for_locked(ns, entry, now_wall, self._today_str(now_wall))
                snapshot = copy.deepcopy(entry)
        if changed and snapshot is not None:
            self._flush_updates(persist=True, snapshots={ns: snapshot} if (enabled and in_cycle) else {})
        return _state_response(ns, snapshot)

    def set_state(self, namespace: str, body: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise StateError("状态内容必须是 JSON 对象")
        ns = normalize_namespace(namespace)
        if "data" in body and set(body) <= {"data", "rules"}:
            params: dict[str, Any] = {"namespace": ns, "data": body["data"]}
            if "rules" in body:
                params["rules"] = body["rules"]
            return self.invoke("set", params)
        return self.invoke("set", {"namespace": ns, "data": body})

    def patch_state(self, namespace: str, body: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise StateError("状态补丁必须是 JSON 对象")
        ns = normalize_namespace(namespace)
        if set(body) <= {"data", "rules"} and ("data" in body or "rules" in body):
            return self.invoke("patch", {"namespace": ns, **{k: body[k] for k in ("data", "rules") if k in body}})
        return self.invoke("patch", {"namespace": ns, "data": dict(body)})

    def delete_state(self, namespace: str) -> dict[str, Any]:
        return self.invoke("clear", {"namespace": normalize_namespace(namespace)})

    # --- Generic invoke() ------------------------------------------------------------------------

    @staticmethod
    def _apply_optional_patch(target: dict[str, Any], p: Mapping[str, Any], *, keys: tuple[str, ...] = ("patch", "data")) -> None:
        for k in keys:
            if k in p and p[k] is not None:
                target.update(_validate_data(p[k]))
                return

    def invoke(self, action: str, params: Mapping[str, Any] | None = None, *, from_page: bool = False) -> dict[str, Any]:
        if not isinstance(action, str) or not action.strip():
            raise StateError("action 必须是非空字符串")
        if params is not None and not isinstance(params, Mapping):
            raise StateError("params 必须是对象")
        act, p = action.strip().lower(), dict(params or {})
        ns = normalize_namespace(p.get("namespace"))

        if act == "clear":
            with self._lock:
                existed = self._namespaces.pop(ns, None) is not None
                enabled = self._is_enabled_locked()
                self._recompute_state_locked()
            self._persist_current()
            self.hub.clear_provider(f"state:{ns}", state="empty" if enabled else "disabled")
            self._notify_schedule()
            return _state_response(ns, None, cleared=existed)

        now_wall = self._wall()
        today_str = self._today_str(now_wall)

        with self._lock:
            in_cycle = self._is_ns_in_cycle_locked(ns)
            if from_page and (not in_cycle or not self._is_enabled_locked()):
                raise StateOfflineError("页面状态已停用或已移出旋钮循环")
            if not in_cycle and act == "start_countdown":
                raise StateOfflineError(f"状态命名空间 state:{ns} 对应的页面未在旋钮循环中，离线状态不能启动后台定时任务")
            existing = self._namespaces.get(ns)
            if existing is not None and in_cycle:
                self._apply_due_rules_for_locked(ns, existing, now_wall, today_str)
            elif existing is None and len(self._namespaces) >= MAX_NAMESPACES:
                raise StateLimitReached(f"持久状态命名空间数量已达上限（{MAX_NAMESPACES} 个）")
            next_data = copy.deepcopy(existing["data"]) if existing is not None else {}
            next_rules = copy.deepcopy(existing["rules"]) if existing is not None else {}

            if act == "set":
                if "data" not in p:
                    raise StateError("set 动作缺少 data 对象")
                next_data = _validate_data(p["data"])
                if "rules" in p:
                    next_rules = _validate_rules(p["rules"], today_str=today_str)
                if not in_cycle and "countdown" in next_rules:
                    raise StateOfflineError(f"状态命名空间 state:{ns} 对应的页面未在旋钮循环中，离线状态不能设置后台倒计时规则")
            elif act == "patch":
                if "data" in p or "patch" in p:
                    self._apply_optional_patch(next_data, p, keys=("data", "patch"))
                else:
                    extra = {k: v for k, v in p.items() if k not in ("namespace", "rules")}
                    if extra:
                        next_data.update(_validate_data(extra))
                if "rules" in p:
                    if p["rules"] is None:
                        next_rules = {}
                    else:
                        if not isinstance(p["rules"], Mapping):
                            raise StateError("rules 必须是对象或 null")
                        merged = dict(next_rules)
                        for rk, rv in p["rules"].items():
                            merged.pop(rk, None) if rv is None else merged.__setitem__(rk, rv)
                        next_rules = _validate_rules(merged, today_str=today_str)
                if not in_cycle and "countdown" in next_rules:
                    raise StateOfflineError(f"状态命名空间 state:{ns} 对应的页面未在旋钮循环中，离线状态不能设置后台倒计时规则")
            elif act in ("increment", "inc", "next", "right", "decrement", "dec", "prev", "left"):
                field_name = _validate_field_name(p, "count")
                step = _validate_number(p.get("delta", p.get("step", 1)), "step")
                signed = step if act in ("increment", "inc", "next", "right") else -step
                raw_cur = next_data.get(field_name, p.get("default", 0))
                if isinstance(raw_cur, bool) or not isinstance(raw_cur, (int, float)) or not math.isfinite(raw_cur):
                    raw_cur = 0
                val: int | float = raw_cur + signed
                if p.get("min") is not None:
                    val = max(val, _validate_number(p["min"], "min"))
                if p.get("max") is not None:
                    val = min(val, _validate_number(p["max"], "max"))
                if isinstance(val, float):
                    val = int(val) if (val.is_integer() and isinstance(raw_cur, int) and isinstance(signed, int)) else round(val, 6)
                next_data[field_name] = val
            elif act == "cycle" or (act in ("toggle", "primary") and isinstance(p.get("choices"), list)):
                field_name = _validate_field_name(p, "mode")
                choices = p.get("choices")
                if not isinstance(choices, list) or not choices:
                    raise StateError("cycle 动作需要非空的 choices 数组" if act == "cycle" else "choices 不能为空数组")
                _validate_json_value(choices, MAX_STATE_DEPTH - 1)
                raw_step = p.get("step", 1)
                if act == "cycle":
                    if isinstance(raw_step, bool) or not isinstance(raw_step, int):
                        raise StateError("step 必须是整数")
                    step_int = raw_step
                else:
                    step_int = int(_validate_number(raw_step, "step"))
                cur_val = next_data.get(field_name)
                try:
                    chosen = choices[(choices.index(cur_val) + step_int) % len(choices)]
                except ValueError:
                    chosen = choices[0 if step_int >= 0 else -1]
                next_data[field_name] = copy.deepcopy(chosen)
            elif act in ("toggle", "primary"):
                field_name = _validate_field_name(p, "active")
                next_data[field_name] = not bool(next_data.get(field_name, False))
            elif act == "start_countdown":
                raw_dur = p.get("duration_s", p.get("seconds"))
                if raw_dur is None:
                    raise StateError("start_countdown 缺少 duration_s")
                dur = _validate_duration(raw_dur, "duration_s")
                cd_obj: dict[str, Any] = {"end_at": round(now_wall + dur, 3), "duration_s": dur}
                if (on_exp := p.get("on_expire")) is not None:
                    if not isinstance(on_exp, Mapping):
                        raise StateError("on_expire 必须是对象")
                    cd_obj["on_expire"] = copy.deepcopy(dict(on_exp))
                next_rules = _validate_rules({**next_rules, "countdown": cd_obj}, today_str=today_str)
                self._apply_optional_patch(next_data, p)
            elif act == "stop_countdown":
                next_rules.pop("countdown", None)
                self._apply_optional_patch(next_data, p, keys=("patch",))
            elif act in ("reset", "secondary"):
                next_rules.pop("countdown", None)
                rv = next_rules.get("reset_values") if isinstance(next_rules.get("reset_values"), Mapping) else {}
                if p.get("data") is not None:
                    next_data = _validate_data(p["data"])
                else:
                    if isinstance(p.get("fields"), list):
                        keys = [f.strip() for f in p["fields"] if isinstance(f, str) and f.strip()]
                    elif isinstance(next_rules.get("daily_reset"), list) and next_rules["daily_reset"]:
                        keys = list(next_rules["daily_reset"])
                    else:
                        keys = list(next_data)
                    _reset_fields(next_data, keys, rv, p.get("values"))
            else:
                raise StateError(f"{self.name} 不支持动作 {action!r}")

            _validate_json_value(next_data, MAX_STATE_DEPTH)
            _check_entry_size(next_data, next_rules)
            entry = {"data": next_data, "rules": next_rules, "updated_at": round(float(now_wall), 3)}
            self._namespaces[ns] = entry
            # Publish immediately, but coalesce frequent page updates (e.g. every key
            # pulse) into one disk write per second using the existing scheduler.
            if from_page and self.cache_root is not None and self._save_at is None:
                self._save_at = self._now() + 1.0

        return self._commit_namespace(ns, entry, defer=from_page)


def apply(ctx):
    return ctx.create(StateStoreProvider, persistent=True, cycle_scoped=True)
