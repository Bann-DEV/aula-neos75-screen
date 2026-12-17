"""Per-page live data feeds: typed envelopes, incremental revisions, authorization and TTL expiry.

Keeps high-level or sensitive widget data (`traffic`, `keymap`, external `agent` task/quota channels)
separate from the legacy flat frame dict so pages only receive the topics they subscribe to and are
authorized for. All state is in-memory only; secrets, macro bodies and executable paths are never stored
or exposed to pages.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import keycodes, knobmap, via
from ._provider_util import validate_json_value
from . import contracts, library

FEED_VERSION = 1
SYSTEM_TOPICS = frozenset(c.topic for c in contracts.BUILTINS.values() if c.transport == "system")
# Continuous samples refresh on the normal maintenance cycle unless a page opts in.
STREAMING_TOPICS = frozenset({"traffic", "typing"})
PROVIDER_TOPICS = frozenset(c.topic for c in contracts.BUILTINS.values() if c.transport in ("feed", "native"))
BUILTIN_TOPICS = SYSTEM_TOPICS | PROVIDER_TOPICS
RESERVED_TOPICS = frozenset({
    "traffic", "keymap", "system", "media", "media_history",
    "audio", "weather", "calendar", "lyrics", "typing",
    "timer", "state", "input", "radio", "pip", "companion",
})
PUBLIC_TOPICS = frozenset({"traffic", "weather", "status", "timer", "radio"})
PUBLIC_PREFIXES = ("weather", "custom", "status", "state")
EXTERNAL_PREFIXES = ("agent", "custom", "status")
AGENT_STATES = frozenset({"running", "waiting", "done", "error", "idle"})
STATUS_MODES = frozenset({"onair", "meeting", "focus", "away"})

CHANNEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_FEED_BODY_BYTES = 16 * 1024
MAX_FEED_DEPTH = 6
MAX_EXTERNAL_CHANNELS = 32
MAX_QUOTA_WINDOWS = 4
MIN_TTL_S = 5.0
MAX_TTL_S = 86400.0
DEFAULT_TASK_TTL_S = 600.0
DEFAULT_DONE_TTL_S = 180.0
DEFAULT_QUOTA_TTL_S = 3600.0
DEFAULT_STATUS_TTL_S = 3600.0
RATE_LIMIT_BURST = 12.0
RATE_LIMIT_PER_SEC = 5.0

# Physical Neos75 matrix coordinates -> printed keycap legends (mirrors app/renderer/bindings.js).
_PHYSICAL_ROWS: tuple[tuple[tuple[int, int, str], ...], ...] = (
    ((0, 0, "Esc"), (0, 1, "F1"), (0, 2, "F2"), (0, 3, "F3"), (0, 4, "F4"), (0, 5, "F5"), (0, 6, "F6"),
     (0, 7, "F7"), (0, 8, "F8"), (0, 9, "F9"), (0, 10, "F10"), (0, 11, "F11"), (0, 12, "F12"),
     (0, 13, "PrtSc"), (3, 13, "Ins"), (0, 14, "Del")),
    ((1, 0, "`"), (1, 1, "1"), (1, 2, "2"), (1, 3, "3"), (1, 4, "4"), (1, 5, "5"), (1, 6, "6"),
     (1, 7, "7"), (1, 8, "8"), (1, 9, "9"), (1, 10, "0"), (1, 11, "-"), (1, 12, "="),
     (1, 13, "Bksp"), (1, 14, "Home")),
    ((2, 0, "Tab"), (2, 1, "Q"), (2, 2, "W"), (2, 3, "E"), (2, 4, "R"), (2, 5, "T"), (2, 6, "Y"),
     (2, 7, "U"), (2, 8, "I"), (2, 9, "O"), (2, 10, "P"), (2, 11, "["), (2, 12, "]"),
     (2, 13, "\\"), (2, 14, "End")),
    ((3, 0, "Caps"), (3, 1, "A"), (3, 2, "S"), (3, 3, "D"), (3, 4, "F"), (3, 5, "G"), (3, 6, "H"),
     (3, 7, "J"), (3, 8, "K"), (3, 9, "L"), (3, 10, ";"), (3, 11, "'"), (3, 12, "Enter"), (3, 14, "PgUp")),
    ((4, 0, "LShift"), (4, 1, "Z"), (4, 2, "X"), (4, 3, "C"), (4, 4, "V"), (4, 5, "B"), (4, 6, "N"),
     (4, 7, "M"), (4, 8, ","), (4, 9, "."), (4, 10, "/"), (4, 11, "RShift"), (4, 13, "↑"), (4, 14, "PgDn")),
    ((5, 0, "LCtrl"), (5, 1, "Win"), (5, 2, "LAlt"), (5, 3, "Space"), (5, 6, "RAlt"), (5, 7, "Fn"),
     (5, 11, "RCtrl"), (5, 12, "←"), (5, 13, "↓"), (5, 14, "→")),
    ((5, 10, "上一曲"), (6, 9, "播放"), (6, 10, "下一曲"), (5, 9, "圆键")),
)
_PHYSICAL_ORDER: tuple[tuple[int, int, str], ...] = tuple(item for row in _PHYSICAL_ROWS for item in row)
_KNOB_MATRIX_COORDS = frozenset(via.KNOB_PRESS.values())


class FeedError(Exception):
    """Base error for widget feed API validation or policy failures."""

    status: int = 400


class FeedBadRequest(FeedError):
    status = 400


class FeedForbidden(FeedError):
    status = 403


class FeedLimitReached(FeedError):
    status = 409


class FeedRateLimited(FeedError):
    status = 429


class FeedPayloadTooLarge(FeedError):
    status = 413


def _norm_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path.resolve()))


def _is_relative(path: Path, folder: Path) -> bool:
    try:
        Path(_norm_path(path)).relative_to(Path(_norm_path(folder)))
    except ValueError:
        return False
    return True


def is_builtin_page(path: Path) -> bool:
    """Trust follows the verified package, including an independently installed copy."""
    from . import plugins
    package = plugins.page_package(path)
    if package:
        return package["verified"]
    # Legacy SDK callers can still pass an original source path directly.
    return path.parent in (library.ROOT / "design/neos", library.ROOT / "design/widgets") and not path.is_symlink()


def service_id(folder: Path, service: str) -> str:
    return hashlib.sha256(os.fsencode(_norm_path(folder) + "\0" + service)).hexdigest()


def companion_id(path: Path) -> str:
    from . import plugins
    service = plugins.binding(path)
    if service:
        return service_id(path.parent, service["id"])
    return hashlib.sha256(os.fsencode(_norm_path(path))).hexdigest()


def has_companion(path: Path) -> bool:
    attrs = library.page_attributes(path)
    return "companion" in re.split(r"[\s,]+", attrs.get("data-feeds", "").lower()) and not is_builtin_page(path)


def normalize_external_channel(raw: str) -> str:
    """Validate and normalize an external push channel (`agent*`, `custom:<slug>`, `status*`)."""
    if not isinstance(raw, str):
        raise FeedBadRequest("频道名称必须是字符串")
    name = raw.strip().lower()
    if not name:
        raise FeedBadRequest("缺少频道名称")
    base = name.split(":", 1)[0]
    if name in RESERVED_TOPICS or base in RESERVED_TOPICS:
        raise FeedForbidden(f"保留的系统主题 {name!r} 不能通过外部接口写入")
    if name in ("agent", "status"):
        return name
    if name == "custom":
        raise FeedBadRequest("custom 频道必须指定名称（例如 custom:my_feed）")
    if ":" in name:
        prefix, slug = name.split(":", 1)
        if prefix in EXTERNAL_PREFIXES and CHANNEL_SLUG_RE.match(slug):
            return f"{prefix}:{slug}"
    raise FeedBadRequest(f"未允许的外部频道 {raw!r}（仅支持 agent[:名称]、custom:<名称> 或 status[:名称]）")


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _resolve_prefixed_slug_opt(prefix: str, raw: str | None, *, allow_bare: bool) -> str | None:
    text = (raw or "").strip().lower()
    if not text:
        return prefix if allow_bare else None
    if allow_bare and text in ("default", prefix):
        return prefix
    slug = text[len(prefix) + 1:] if text.startswith(prefix + ":") else text
    return f"{prefix}:{slug}" if CHANNEL_SLUG_RE.match(slug) else None


def _resolve_weather_opt(raw: str | None) -> str | None:
    if raw is None:
        return "weather"
    if _has_control_chars(raw):
        return None
    cleaned = re.sub(r"\s+", " ", raw.strip())[:64].lower()
    return f"weather:{cleaned}" if cleaned else "weather"


def resolve_subscription_spec(spec: str, query_opts: Mapping[str, str] | None = None) -> tuple[str, str | None] | None:
    """Resolve one `data-feeds` token into `(alias_in_DATA_feeds, source_key_or_None)`."""
    token = (spec or "").strip()
    if not token:
        return None
    low = token.lower()
    if low == "state":
        return None
    if low in BUILTIN_TOPICS or low in ("agent", "status"):
        return low, low
    if ":" not in token:
        return None

    opts = query_opts or {}
    prefix, rhs = token.split(":", 1)
    prefix, rhs = prefix.strip().lower(), rhs.strip()
    opt_key = rhs[1:-1].strip() if len(rhs) > 2 and rhs[0] == "{" and rhs[-1] == "}" else None

    if prefix == "weather":
        if opt_key is not None:
            return "weather", _resolve_weather_opt(opts.get(opt_key))
        if not rhs or _has_control_chars(rhs):
            return "weather", None
        cleaned = re.sub(r"\s+", " ", rhs)[:64].lower()
        return ("weather", f"weather:{cleaned}") if cleaned else ("weather", None)

    if prefix in ("agent", "status", "custom", "state"):
        allow_bare = prefix in ("agent", "status")
        if opt_key is not None:
            return prefix, _resolve_prefixed_slug_opt(prefix, opts.get(opt_key), allow_bare=allow_bare)
        slug = rhs.lower()
        if CHANNEL_SLUG_RE.match(slug):
            full = f"{prefix}:{slug}"
            return (prefix if allow_bare else full), full
        return prefix, None
    return None


def parse_feed_specs(raw: str | None, query_opts: Mapping[str, str] | None = None) -> dict[str, str | None]:
    """Parse `<body data-feeds="...">` into `{alias: source_key_or_None}`."""
    if not raw or not isinstance(raw, str):
        return {}
    out: dict[str, str | None] = {}
    for token in re.split(r"[\s,]+", raw.strip()):
        resolved = resolve_subscription_spec(token, query_opts)
        if resolved is not None:
            out[resolved[0]] = resolved[1]
    return out


class FeedPolicy:
    """Authorization policy mapping `(widget, source_key) -> bool` using canonical paths, never stems."""

    registry = None

    def __init__(self, grants: Mapping[str, list[str]] | None = None) -> None:
        self._lock = threading.Lock()
        self._grants: dict[str, tuple[str, ...]] = {}
        self.set_grants(grants or {})

    def set_grants(self, grants: Mapping[str, list[str]] | None) -> None:
        normalized: dict[str, tuple[str, ...]] = {}
        for target, topics in (grants or {}).items():
            if not isinstance(target, str) or not target.strip():
                continue
            key = target.strip()
            if key.startswith("custom:"):
                key = "custom:" + key[7:].strip().lower()
            else:
                try:
                    key = _norm_path(Path(key))
                except OSError:
                    continue
            cleaned = tuple(dict.fromkeys(str(t).strip().lower() for t in (topics or ()) if str(t).strip()))
            if cleaned:
                normalized[key] = cleaned
        with self._lock:
            self._grants = normalized

    @staticmethod
    def _matches(granted: tuple[str, ...], source_key: str) -> bool:
        for rule in granted:
            if rule == "*" or rule == source_key:
                return True
            if rule.endswith(":*"):
                prefix = rule[:-2]
                if source_key == prefix or source_key.startswith(prefix + ":"):
                    return True
        return False

    @staticmethod
    def _has_prefix(source_key: str, prefixes: tuple[str, ...]) -> bool:
        return any(source_key.startswith(p + ":") and len(source_key) > len(p) + 1 for p in prefixes)

    def subscriptions(self, widget, spec, options):
        parsed = parse_feed_specs(spec, options)
        result = {alias: (topic, self.is_authorized(widget, topic)) for alias, topic in parsed.items()}
        if has_companion(widget.path):
            result["companion"] = ("companion:" + companion_id(widget.path), True)
        return result

    def is_authorized(self, widget: library.Widget, source_key: str | None) -> bool:
        if not source_key:
            return False
        if source_key in PUBLIC_TOPICS or self._has_prefix(source_key, PUBLIC_PREFIXES):
            return True
        if is_builtin_page(widget.path):
            if source_key == "state":
                return False
            return source_key in BUILTIN_TOPICS or source_key in ("agent", "status") or self._has_prefix(
                source_key, ("weather", "agent", "status", "custom", "state")
            )
        with self._lock:
            grants = dict(self._grants)
        if not grants:
            return False
        norm = _norm_path(widget.path)
        if norm in grants and self._matches(grants[norm], source_key):
            return True
        if _is_relative(widget.path, library.CUSTOM_DIR):
            custom_key = "custom:" + widget.stem.lower()
            return custom_key in grants and self._matches(grants[custom_key], source_key)
        return False


def _check_depth(obj: object, limit: int = MAX_FEED_DEPTH, depth: int = 0) -> None:
    if depth > limit:
        raise FeedBadRequest(f"数据嵌套层级超过上限（最多 {limit} 层）")
    items = obj.values() if isinstance(obj, dict) else (obj if isinstance(obj, list) else ())
    for item in items:
        _check_depth(item, limit, depth + 1)


def _clean_text(value: object, field_name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise FeedBadRequest(f"{field_name} 必须是字符串")
    return re.sub(r"[\r\n\t]+", " ", value).strip()[:max_len]


def _clean_percent(value: object, field_name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise FeedBadRequest(f"{field_name} 必须是有限数字")
    p = max(0.0, min(100.0, float(value)))
    return int(round(p)) if abs(p - round(p)) < 1e-6 else round(p, 1)


def _clean_ttl(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise FeedBadRequest(f"{field_name} 必须是有限秒数")
    val = float(value)
    if not MIN_TTL_S <= val <= MAX_TTL_S:
        raise FeedBadRequest(f"{field_name} 必须在 {int(MIN_TTL_S)}–{int(MAX_TTL_S)} 秒之间")
    return val


def _require_object(body: object, allowed_keys: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise FeedBadRequest("推送内容必须是 JSON 对象")
    _check_depth(body)
    if allowed_keys is not None:
        unknown = sorted(set(body) - allowed_keys)
        if unknown:
            raise FeedBadRequest(f"不支持的字段：{', '.join(unknown)}")
    return body


def validate_agent_payload(body: object) -> dict[str, Any]:
    """Validate an external push body for an `agent` / `agent:<slug>` channel."""
    data = _require_object(
        body,
        {"source", "project", "state", "title", "progress", "ttl", "task_ttl", "windows", "quota_ttl", "replace"},
    )
    replace = data.get("replace", False)
    if not isinstance(replace, bool):
        raise FeedBadRequest("replace 必须是布尔值")

    out: dict[str, Any] = {"replace": replace}
    for key in ("source", "project"):
        if key in data and data[key] is not None:
            out[key] = _clean_text(data[key], key, 48)

    has_task = any(k in data for k in ("state", "title", "progress"))
    if has_task:
        raw_state = data.get("state")
        if raw_state in (None, "", "idle"):
            out["task"] = None
        else:
            if not isinstance(raw_state, str) or raw_state not in AGENT_STATES:
                raise FeedBadRequest("state 必须是 running、waiting、done、error 或 idle")
            title = _clean_text(data.get("title", ""), "title", 160) if data.get("title") is not None else ""
            raw_prog = data.get("progress")
            progress = _clean_percent(raw_prog, "progress") if raw_prog is not None else None
            default_ttl = DEFAULT_DONE_TTL_S if raw_state in ("done", "error") else DEFAULT_TASK_TTL_S
            ttl_raw = data.get("task_ttl", data.get("ttl"))
            ttl = _clean_ttl(ttl_raw, "ttl") if ttl_raw is not None else default_ttl
            out["task"] = {"state": raw_state, "title": title, "progress": progress, "ttl": ttl}

    has_quota = "windows" in data
    if has_quota:
        raw_windows = data["windows"]
        if raw_windows in (None, []):
            out["windows"] = None
        else:
            if not isinstance(raw_windows, list):
                raise FeedBadRequest("windows 必须是数组")
            if len(raw_windows) > MAX_QUOTA_WINDOWS:
                raise FeedBadRequest(f"windows 最多包含 {MAX_QUOTA_WINDOWS} 项")
            cleaned_windows: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_windows):
                if not isinstance(item, dict):
                    raise FeedBadRequest(f"windows[{idx}] 必须是对象")
                label = _clean_text(item.get("label", ""), f"windows[{idx}].label", 32)
                if not label:
                    raise FeedBadRequest(f"windows[{idx}].label 不能为空")
                reset = _clean_text(item.get("reset", ""), f"windows[{idx}].reset", 48) if item.get("reset") is not None else ""
                cleaned_windows.append({"label": label, "used": _clean_percent(item.get("used"), f"windows[{idx}].used"), "reset": reset})
            qttl_raw = data.get("quota_ttl")
            if qttl_raw is None and not has_task and data.get("ttl") is not None:
                qttl_raw = data["ttl"]
            out["windows"] = cleaned_windows
            out["quota_ttl"] = _clean_ttl(qttl_raw, "quota_ttl") if qttl_raw is not None else DEFAULT_QUOTA_TTL_S

    if not has_task and not has_quota and not replace:
        raise FeedBadRequest("至少需要提供任务字段（state/title/progress）或用量字段（windows）")
    return out


def validate_custom_payload(body: object) -> dict[str, Any]:
    """Validate an external push body for a `custom:<slug>` channel."""
    if not isinstance(body, dict):
        raise FeedBadRequest("推送内容必须是 JSON 对象")
    validate_json_value(
        body,
        max_depth=MAX_FEED_DEPTH,
        error_cls=FeedBadRequest,
        depth_msg=f"数据嵌套层级超过上限（最多 {MAX_FEED_DEPTH} 层）",
        non_finite_msg="数值必须是有限数字",
        key_msg="JSON 对象键必须是字符串",
    )
    if len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_FEED_BODY_BYTES:
        raise FeedPayloadTooLarge(f"推送内容过大（上限 {MAX_FEED_BODY_BYTES} 字节）")

    if "data" in body and set(body) <= {"data", "ttl", "state"}:
        raw_state = body.get("state", "ready")
        if not isinstance(raw_state, str) or raw_state not in ("ready", "stale"):
            raise FeedBadRequest("state 必须是 ready 或 stale")
        ttl_raw = body.get("ttl")
        return {"value": copy.deepcopy(body["data"]), "ttl": _clean_ttl(ttl_raw, "ttl") if ttl_raw is not None else None, "state": raw_state}

    payload = copy.deepcopy(body)
    ttl_raw = payload.pop("ttl", None)
    ttl = _clean_ttl(ttl_raw, "ttl") if ttl_raw is not None else None
    if not payload:
        raise FeedBadRequest('推送内容不能为空对象（如需写入空对象，请使用 {"data": {}}）')
    return {"value": payload, "ttl": ttl, "state": "ready"}


def validate_status_payload(body: object) -> dict[str, Any]:
    """Validate an external push body for a `status` / `status:<slug>` channel."""
    data = _require_object(body, {"mode", "sub", "ttl"})
    raw_mode = data.get("mode")
    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    if mode not in STATUS_MODES:
        raise FeedBadRequest("mode 必须是 onair、meeting、focus 或 away")
    sub = _clean_text(data.get("sub", ""), "sub", 80) if data.get("sub") is not None else ""
    ttl_raw = data.get("ttl")
    return {"mode": mode, "sub": sub, "ttl": _clean_ttl(ttl_raw, "ttl") if ttl_raw is not None else DEFAULT_STATUS_TTL_S}


def _make_envelope(
    rev: int,
    state: str,
    value: Any,
    *,
    updated_at: float | None = None,
    expires_at: float | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    env: dict[str, Any] = {"v": FEED_VERSION, "rev": rev, "state": state, "value": value}
    if updated_at is not None:
        env["updated_at"] = round(updated_at, 3)
    if expires_at is not None:
        env["expires_at"] = round(expires_at, 3)
    if error:
        env["error"] = error
    return env


@dataclass
class _SystemFeed:
    rev: int = 0
    state: str = "empty"
    value: Any = None
    updated_at: float | None = None
    error: str | None = None

    def envelope(self) -> dict[str, Any]:
        return _make_envelope(
            self.rev, self.state, copy.deepcopy(self.value), updated_at=self.updated_at, error=self.error
        )


@dataclass
class _ValueChannel:
    family: str
    rev: int = 0
    state: str = "empty"
    value: Any = None
    active_flag: bool = False
    deadline: float | None = None
    expires_at: float | None = None
    updated_at: float | None = None

    @property
    def active(self) -> bool:
        return self.active_flag

    def clear(self) -> None:
        self.active_flag = False
        self.state = "empty"
        self.value = None
        self.deadline = None
        self.expires_at = None

    def apply_push(self, state: str, value: Any, ttl: float | None, now_mono: float, now_wall: float) -> None:
        self.state = state
        self.value = copy.deepcopy(value)
        self.active_flag = True
        self.deadline = (now_mono + ttl) if ttl is not None else None
        self.expires_at = (now_wall + ttl) if ttl is not None else None

    def expire(self, now_mono: float) -> bool:
        if self.active_flag and self.deadline is not None and now_mono >= self.deadline:
            self.clear()
            return True
        return False

    def deadlines(self) -> list[float]:
        return [self.deadline] if self.deadline is not None else []

    def envelope(self) -> dict[str, Any]:
        if not self.active_flag:
            return _make_envelope(self.rev, "empty", None, updated_at=self.updated_at)
        return _make_envelope(
            self.rev, self.state, copy.deepcopy(self.value),
            updated_at=self.updated_at, expires_at=self.expires_at,
        )


@dataclass
class _AgentChannel:
    rev: int = 0
    source: str = ""
    project: str = ""
    task: dict[str, Any] | None = None
    task_deadline: float | None = None
    task_expires_at: float | None = None
    quota_source: str = ""
    quota_project: str = ""
    windows: list[dict[str, Any]] | None = None
    quota_deadline: float | None = None
    quota_expires_at: float | None = None
    updated_at: float | None = None

    @property
    def active(self) -> bool:
        return self.task is not None or bool(self.windows)

    def clear_task(self) -> None:
        self.task = None
        self.task_deadline = None
        self.task_expires_at = None

    def clear_quota(self) -> None:
        self.windows = None
        self.quota_deadline = None
        self.quota_expires_at = None

    def clear_all(self) -> None:
        self.clear_task()
        self.clear_quota()
        self.source = self.project = self.quota_source = self.quota_project = ""

    def apply_push(self, parsed: Mapping[str, Any], now_mono: float, now_wall: float) -> None:
        if parsed["replace"]:
            self.clear_all()
        if "source" in parsed:
            self.source = parsed["source"]
        if "project" in parsed:
            self.project = parsed["project"]
        if "task" in parsed:
            t = parsed["task"]
            if t is None:
                self.clear_task()
            else:
                self.task = {
                    "state": t["state"],
                    "title": t["title"],
                    "progress": t["progress"],
                    "source": parsed.get("source", self.source),
                    "project": parsed.get("project", self.project),
                }
                self.task_deadline = now_mono + t["ttl"]
                self.task_expires_at = now_wall + t["ttl"]
        if "windows" in parsed:
            w = parsed["windows"]
            if w is None:
                self.clear_quota()
            else:
                self.windows = copy.deepcopy(w)
                self.quota_source = parsed.get("source", self.source or self.quota_source)
                self.quota_project = parsed.get("project", self.project or self.quota_project)
                self.quota_deadline = now_mono + parsed["quota_ttl"]
                self.quota_expires_at = now_wall + parsed["quota_ttl"]

    def expire(self, now_mono: float) -> bool:
        touched = False
        if self.task is not None and self.task_deadline is not None and now_mono >= self.task_deadline:
            self.clear_task()
            touched = True
        if self.windows is not None and self.quota_deadline is not None and now_mono >= self.quota_deadline:
            self.clear_quota()
            touched = True
        return touched

    def deadlines(self) -> list[float]:
        return [t for t in (self.task_deadline, self.quota_deadline) if t is not None]

    def envelope(self) -> dict[str, Any]:
        if not self.active:
            return _make_envelope(self.rev, "empty", None, updated_at=self.updated_at)
        val = {
            "source": (self.task.get("source") if self.task else "") or self.source or self.quota_source,
            "project": (self.task.get("project") if self.task else "") or self.project or self.quota_project,
            "state": self.task["state"] if self.task else None,
            "title": self.task["title"] if self.task else "",
            "progress": self.task["progress"] if self.task else None,
            "windows": copy.deepcopy(self.windows) if self.windows else [],
        }
        exp = [t for t in (self.task_expires_at, self.quota_expires_at) if t is not None]
        return _make_envelope(
            self.rev, "ready", val, updated_at=self.updated_at, expires_at=max(exp) if exp else None
        )


@dataclass
class _TokenBucket:
    tokens: float = RATE_LIMIT_BURST
    at: float = 0.0


class FeedHub:
    """Thread-safe hub for system read-only feeds and authenticated external push channels."""

    def __init__(
        self,
        *,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self._now = now
        self._wall = wall
        self._on_change = on_change
        self._lock = threading.RLock()
        self._system: dict[str, _SystemFeed] = {t: _SystemFeed() for t in SYSTEM_TOPICS}
        self._external: dict[str, _AgentChannel | _ValueChannel] = {}
        self._revs: dict[str, int] = {}
        self._buckets: dict[str, _TokenBucket] = {}

    def set_on_change(self, callback: Callable[[str], None] | None) -> None:
        with self._lock:
            self._on_change = callback

    def _notify(self, topic: str) -> None:
        cb = self._on_change
        if cb is not None:
            cb(topic)

    def _next_rev(self, topic: str) -> int:
        rev = self._revs.get(topic, 0) + 1
        self._revs[topic] = rev
        return rev

    # --- system and provider feeds ---------------------------------------------------------------

    @staticmethod
    def _validate_provider_topic(topic: str) -> str:
        if not isinstance(topic, str):
            raise ValueError("topic must be a string")
        cleaned = topic.strip()
        if not cleaned or _has_control_chars(cleaned):
            raise ValueError(f"invalid provider topic: {topic!r}")
        if cleaned.split(":", 1)[0].lower() in EXTERNAL_PREFIXES:
            raise ValueError(f"external channel cannot be published via publish_provider: {topic!r}")
        return cleaned

    def publish_provider(
        self,
        topic: str,
        value: Any,
        *,
        state: str = "ready",
        stale: bool = False,
        updated_at: float | None = None,
        error: str | None = None,
    ) -> int:
        name = self._validate_provider_topic(topic)
        if not isinstance(state, str) or not state.strip():
            raise ValueError("state must be a non-empty string")
        effective_state = "stale" if stale else state.strip()
        snapshot = copy.deepcopy(value) if value is not None else None
        err_text = str(error) if error else None
        changed = False
        with self._lock:
            slot = self._system.setdefault(name, _SystemFeed())
            if slot.state != effective_state or slot.value != snapshot or slot.error != err_text:
                slot.rev = self._next_rev(name)
                slot.state = effective_state
                slot.value = snapshot
                slot.error = err_text
                slot.updated_at = self._wall() if updated_at is None else float(updated_at)
                changed = True
            elif updated_at is not None:
                slot.updated_at = float(updated_at)
            rev = slot.rev
        if changed:
            self._notify(name)
        return rev

    def clear_provider(self, topic: str, *, state: str = "empty", error: str | None = None) -> int:
        return self.publish_provider(topic, None, state=state, error=error)

    def clear_matching(
        self,
        predicate: Callable[[str], bool],
        *,
        state: str = "disabled",
        default_topics: Iterable[str] = (),
    ) -> list[str]:
        with self._lock:
            targets = {name for name in self._system if predicate(name)}
        for topic in default_topics:
            if isinstance(topic, str) and topic.strip() and predicate(topic.strip()):
                targets.add(topic.strip())
        cleared = sorted(targets)
        for topic in cleared:
            self.clear_provider(topic, state=state)
        return cleared

    def publish_system(self, topic: str, value: Any, *, state: str = "ready") -> int:
        if topic not in SYSTEM_TOPICS:
            raise ValueError(f"unknown system topic: {topic!r}")
        return self.publish_provider(topic, value, state=state)

    def clear_system(self, topic: str, *, state: str = "empty") -> int:
        return self.publish_system(topic, None, state=state)

    # --- external channels -----------------------------------------------------------------------

    def _consume_rate_limit(self, channel: str, now_mono: float) -> None:
        bucket = self._buckets.setdefault(channel, _TokenBucket(tokens=RATE_LIMIT_BURST, at=now_mono))
        bucket.tokens = min(RATE_LIMIT_BURST, bucket.tokens + max(0.0, now_mono - bucket.at) * RATE_LIMIT_PER_SEC)
        bucket.at = now_mono
        if bucket.tokens < 1.0:
            raise FeedRateLimited(f"频道 {channel} 更新过于频繁，请稍后重试")
        bucket.tokens -= 1.0

    def check_rate(self, channel: str) -> None:
        with self._lock:
            self._consume_rate_limit(channel, self._now())

    def push_external(self, raw_channel: str, body: object) -> dict[str, Any]:
        channel = normalize_external_channel(raw_channel)
        family = channel.split(":", 1)[0]
        validators = {"agent": validate_agent_payload, "custom": validate_custom_payload, "status": validate_status_payload}
        parsed = validators[family](body)

        now_mono, now_wall = self._now(), self._wall()
        with self._lock:
            self._expire_locked(now_mono, now_wall)
            self._consume_rate_limit(channel, now_mono)
            existing = self._external.get(channel)
            if (existing is None or not existing.active) and sum(1 for ch in self._external.values() if ch.active) >= MAX_EXTERNAL_CHANNELS:
                raise FeedLimitReached(f"外部推送频道数量已达上限（{MAX_EXTERNAL_CHANNELS} 个）")

            if family == "agent":
                slot: _AgentChannel | _ValueChannel = (
                    existing if isinstance(existing, _AgentChannel) else _AgentChannel(rev=self._revs.get(channel, 0))
                )
                slot.apply_push(parsed, now_mono, now_wall)
            else:
                slot = (
                    existing if isinstance(existing, _ValueChannel) else _ValueChannel(family=family, rev=self._revs.get(channel, 0))
                )
                val = parsed["value"] if family == "custom" else {"mode": parsed["mode"], "sub": parsed["sub"]}
                slot.apply_push(parsed.get("state", "ready"), val, parsed["ttl"], now_mono, now_wall)

            slot.rev = self._next_rev(channel)
            slot.updated_at = now_wall
            self._external[channel] = slot
            result = self._channel_meta(channel, slot)
        self._notify(channel)
        return result

    def clear_external(self, raw_channel: str, *, part: str | None = None) -> dict[str, Any]:
        channel = normalize_external_channel(raw_channel)
        family = channel.split(":", 1)[0]
        if family == "agent":
            if part not in (None, "", "all", "task", "quota"):
                raise FeedBadRequest("part 必须是 task、quota 或省略")
        elif part not in (None, "", "all"):
            raise FeedBadRequest(f"{family} 频道不支持按 part 清除")

        now_mono, now_wall = self._now(), self._wall()
        changed = False
        with self._lock:
            self._expire_locked(now_mono, now_wall)
            slot = self._external.get(channel)
            if family == "agent":
                if not isinstance(slot, _AgentChannel):
                    slot = _AgentChannel(rev=self._revs.get(channel, 0))
                    self._external[channel] = slot
                if part == "task":
                    had = slot.task is not None
                    if had:
                        slot.clear_task()
                elif part == "quota":
                    had = slot.windows is not None
                    if had:
                        slot.clear_quota()
                else:
                    had = slot.active or slot.rev == 0
                    slot.clear_all()
            else:
                if not isinstance(slot, _ValueChannel):
                    slot = _ValueChannel(family=family, rev=self._revs.get(channel, 0))
                    self._external[channel] = slot
                had = slot.active or slot.rev == 0
                slot.clear()
            if had:
                slot.rev = self._next_rev(channel)
                slot.updated_at = now_wall
                changed = True
            result = self._channel_meta(channel, slot)
        if changed:
            self._notify(channel)
        return result

    def _expire_locked(self, now_mono: float, now_wall: float) -> list[str]:
        expired: list[str] = []
        for channel, slot in list(self._external.items()):
            if slot.expire(now_mono):
                slot.rev = self._next_rev(channel)
                slot.updated_at = now_wall
                expired.append(channel)
        return expired

    def expire_due(self) -> list[str]:
        with self._lock:
            expired = self._expire_locked(self._now(), self._wall())
        for channel in expired:
            self._notify(channel)
        return expired

    def next_expiry(self) -> float | None:
        with self._lock:
            deadlines = [d for slot in self._external.values() for d in slot.deadlines()]
            return min(deadlines) if deadlines else None

    def get(self, topic: str) -> dict[str, Any]:
        self.expire_due()
        with self._lock:
            if topic in self._system:
                return self._system[topic].envelope()
            ext = self._external.get(topic)
            if ext is not None:
                return ext.envelope()
            return _make_envelope(self._revs.get(topic, 0), "empty", None)

    @staticmethod
    def _channel_meta(channel: str, slot: _AgentChannel | _ValueChannel) -> dict[str, Any]:
        env = slot.envelope()
        meta: dict[str, Any] = {
            "channel": channel,
            "kind": "external",
            "family": "agent" if isinstance(slot, _AgentChannel) else slot.family,
            "v": env["v"],
            "rev": env["rev"],
            "state": env["state"],
            "updated_at": env.get("updated_at"),
            "expires_at": env.get("expires_at"),
        }
        if isinstance(slot, _AgentChannel):
            meta.update({
                "has_task": slot.task is not None,
                "has_quota": bool(slot.windows),
                "task_expires_at": round(slot.task_expires_at, 3) if slot.task_expires_at is not None else None,
                "quota_expires_at": round(slot.quota_expires_at, 3) if slot.quota_expires_at is not None else None,
            })
        return meta

    def describe(self) -> dict[str, Any]:
        self.expire_due()
        with self._lock:
            topics: dict[str, dict[str, Any]] = {}
            for name, slot in sorted(self._system.items()):
                if name not in SYSTEM_TOPICS and slot.rev == 0 and slot.state == "empty":
                    continue
                meta: dict[str, Any] = {
                    "channel": name,
                    "kind": "system" if name in SYSTEM_TOPICS else "provider",
                    "v": FEED_VERSION,
                    "rev": slot.rev,
                    "state": slot.state,
                    "updated_at": round(slot.updated_at, 3) if slot.updated_at is not None else None,
                }
                if slot.error:
                    meta["error"] = slot.error
                topics[name] = meta
            for name, slot in sorted(self._external.items()):
                if slot.active or slot.rev > 0:
                    topics[name] = self._channel_meta(name, slot)
            return {"v": FEED_VERSION, "topics": topics}


# --- read-only keymap summary builder ------------------------------------------------------------

_TURN_PAIRS: dict[frozenset[str], str] = {
    frozenset(("volume_up", "volume_down")): "调节音量",
    frozenset(("page_next", "page_prev")): "切换页面",
    frozenset(("scroll_down", "scroll_up")): "上下滚动",
    frozenset(("scroll_right", "scroll_left")): "左右滚动",
    frozenset(("zoom_in", "zoom_out")): "缩放画面",
    frozenset(("media_next", "media_prev")): "切换曲目",
    frozenset(("page_input",)): "交给当前页",
    frozenset(("cycle_style",)): "切换样式",
    frozenset(("none",)): "禁用",
}

_SHORT_ACTION_LABELS: dict[str, str] = {
    "none": "禁用", "page_next": "下一页", "page_prev": "上一页",
    "cycle_style": "切换样式", "page_input": "交给当前页",
    "volume_up": "音量 +", "volume_down": "音量 −", "mute": "静音",
    "play_pause": "播放 / 暂停", "media_next": "下一首", "media_prev": "上一首",
    "scroll_up": "向上滚动", "scroll_down": "向下滚动", "scroll_left": "向左滚动", "scroll_right": "向右滚动",
    "zoom_in": "放大", "zoom_out": "缩小",
}

_SHORTCUT_NAMES: dict[str, str] = {
    "ctrl": "Ctrl", "control": "Ctrl", "shift": "Shift", "alt": "Alt",
    "opt": "Opt", "option": "Opt", "win": "Win", "cmd": "Cmd", "command": "Cmd",
    "meta": "Meta", "esc": "Esc", "tab": "Tab", "enter": "Enter", "space": "Space",
}

_STOCK_KNOB_CODES: dict[tuple[str, str], int] = {
    ("volume", "cw"): 0xA9, ("volume", "ccw"): 0xAA, ("volume", "press"): 0xA8,
    ("screen", "cw"): keycodes.QK_KB + 15, ("screen", "ccw"): keycodes.QK_KB + 16, ("screen", "press"): 0xB2,
}

_DEFAULT_KNOB_LABELS: dict[tuple[str, str], tuple[str, str]] = {
    ("volume", "cw"): ("volume_up", "音量 +"), ("volume", "ccw"): ("volume_down", "音量 −"),
    ("volume", "press"): ("mute", "静音"), ("screen", "cw"): ("page_next", "下一页"),
    ("screen", "ccw"): ("page_prev", "上一页"), ("screen", "press"): ("calculator", "打开计算器"),
}


def _format_shortcut(keys: str) -> str:
    parts = []
    for tok in (keys or "").replace(" ", "").split("+"):
        t = tok.strip()
        if t:
            low = t.lower()
            parts.append(_SHORTCUT_NAMES.get(low, t.upper() if len(t) == 1 or (low.startswith("f") and low[1:].isdigit()) else t))
    return "+".join(parts) or "快捷键"


def _describe_pc_gesture(
    knob: str,
    gesture: str,
    config: Mapping[str, Any],
    via_knob: Mapping[str, int] | None = None,
) -> tuple[str, str]:
    """Return `(resolved_action_id, human_label)` without ever exposing program paths or URLs."""
    entry = (config.get(knob) or {}).get(gesture) if config.get("enabled", True) else None
    action = (entry or {}).get("action", "default")
    if action == "default":
        if gesture in ("hold_cw", "hold_ccw"):
            return "default", ""
        code = via_knob.get(gesture) if via_knob else None
        if code and not keycodes.forbidden(code) and code != _STOCK_KNOB_CODES.get((knob, gesture)):
            desc = keycodes.describe(code)
            return "via", desc.get("name") or desc.get("label") or "自定义"
        return _DEFAULT_KNOB_LABELS[(knob, gesture)]
    if action == "keys":
        return "keys", _format_shortcut(str(entry.get("keys") or ""))
    if action == "run":
        target = str(entry.get("target") or "").strip().lower()
        return "run", "打开网址" if target.startswith(("http://", "https://")) else "打开程序"
    return action, _SHORT_ACTION_LABELS.get(action, knobmap.ACTIONS.get(action, (action,))[0])


def _describe_turn_pair(
    knob: str, cw_g: str, ccw_g: str, config: Mapping[str, Any], via_knob: Mapping[str, int] | None = None
) -> str:
    cw_id, cw_lbl = _describe_pc_gesture(knob, cw_g, config, via_knob)
    ccw_id, ccw_lbl = _describe_pc_gesture(knob, ccw_g, config, via_knob)
    if not cw_lbl and not ccw_lbl:
        return ""
    pair_lbl = _TURN_PAIRS.get(frozenset((cw_id, ccw_id)))
    if pair_lbl:
        return pair_lbl
    if cw_lbl == ccw_lbl:
        return cw_lbl
    return f"{cw_lbl} / {ccw_lbl}" if (cw_lbl and ccw_lbl) else (cw_lbl or ccw_lbl)


def _summarize_tap_dance(td: Mapping[str, Any]) -> str:
    parts = []
    for key, prefix in (("tap", "轻按"), ("hold", "长按"), ("double_tap", "双击"), ("tap_hold", "点按长按")):
        code = int(td.get(key) or 0)
        if code and not keycodes.forbidden(code):
            desc = keycodes.describe(code)
            parts.append(f"{prefix} {desc['label'] or desc['name']}")
    return " · ".join(parts)


def _is_notable_layer0(code: int) -> bool:
    return (
        code > 1
        and not keycodes.forbidden(code)
        and (
            keycodes.QK_MACRO <= code < keycodes.QK_MACRO + 0x20
            or keycodes.QK_TAP_DANCE <= code < keycodes.QK_TAP_DANCE + 0x100
            or keycodes.QK_MODS <= code <= keycodes.QK_MODS_MAX
            or keycodes.QK_MOD_TAP <= code < keycodes.QK_LAYER_TAP + 0x1000
            or keycodes.QK_TO <= code < keycodes.QK_LAYER_TAP_TOGGLE + 0x20
            or keycodes.QK_KB <= code < keycodes.QK_KB + len(keycodes.CUSTOM)
            or code in keycodes.RGB
        )
    )


def _label_keycode(code: int, macro_labels: Mapping[str, Any], td_labels: Mapping[str, Any]) -> str:
    if keycodes.QK_MACRO <= code < keycodes.QK_MACRO + 0x20:
        idx = code - keycodes.QK_MACRO
        return str(macro_labels.get(str(idx)) or "").strip() or f"宏 {idx + 1}"
    if keycodes.QK_TAP_DANCE <= code < keycodes.QK_TAP_DANCE + 0x100:
        idx = code - keycodes.QK_TAP_DANCE
        return str(td_labels.get(str(idx)) or "").strip() or f"高级键 {idx + 1}"
    desc = keycodes.describe(code)
    return desc.get("name") or desc.get("label") or f"0x{code:04X}"


def build_keymap_summary(knob_config: Mapping[str, Any], via_snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build a strictly read-only, privacy-safe summary for the `keymap` feed."""
    encoders = via_snapshot.get("encoders") if via_snapshot else None
    layer0_enc = encoders[0] if encoders else ()
    via_vol = layer0_enc[0] if len(layer0_enc) > 0 else None
    via_scr = layer0_enc[1] if len(layer0_enc) > 1 else None

    summary: dict[str, Any] = {
        "enabled": bool(knob_config.get("enabled", True)),
        "viaReady": via_snapshot is not None,
        "volumeTurn": _describe_turn_pair("volume", "cw", "ccw", knob_config, via_vol),
        "volumePress": _describe_pc_gesture("volume", "press", knob_config, via_vol)[1],
        "volumeHold": _describe_turn_pair("volume", "hold_cw", "hold_ccw", knob_config),
        "screenTurn": _describe_turn_pair("screen", "cw", "ccw", knob_config, via_scr),
        "screenPress": _describe_pc_gesture("screen", "press", knob_config, via_scr)[1],
        "screenHold": _describe_turn_pair("screen", "hold_cw", "hold_ccw", knob_config),
        "macros": [],
        "layers": {},
        "layerCount": 0,
        "layerIndex": None,
        "layer": [],
    }
    if not via_snapshot:
        return summary

    labels = via_snapshot.get("labels") or {}
    macro_labels, td_labels = labels.get("macros") or {}, labels.get("tap_dances") or {}

    macro_rows: list[list[str]] = []
    for idx, count in enumerate(via_snapshot.get("macro_counts") or ()):
        custom_name = str(macro_labels.get(str(idx)) or "").strip()
        if custom_name or count > 0:
            macro_rows.append([f"M{idx + 1}", custom_name or f"已录制（{count} 步）"])
    for td in via_snapshot.get("tap_dances") or ():
        idx = int(td.get("index", 0))
        custom_name = str(td_labels.get(str(idx)) or "").strip()
        auto_desc = _summarize_tap_dance(td)
        if custom_name or auto_desc:
            macro_rows.append([f"TD{idx + 1}", custom_name or auto_desc])
    summary["macros"] = macro_rows[:16]

    keymap = via_snapshot.get("keymap") or []
    summary["layerCount"] = len(keymap)
    layers_out: dict[str, list[list[str]]] = {}
    for layer_idx, matrix in enumerate(keymap):
        rows: list[list[str]] = []
        seen: set[tuple[int, int]] = set()
        for r, c, cap in _PHYSICAL_ORDER:
            if (r, c) in _KNOB_MATRIX_COORDS or (r, c) in seen or not (0 <= r < len(matrix) and 0 <= c < len(matrix[r])):
                continue
            seen.add((r, c))
            code = int(matrix[r][c])
            if code <= 1 or keycodes.forbidden(code) or (layer_idx == 0 and not _is_notable_layer0(code)):
                continue
            rows.append([cap, _label_keycode(code, macro_labels, td_labels)])
            if len(rows) >= 24:
                break
        layers_out[str(layer_idx)] = rows

    summary["layers"] = layers_out
    chosen = next((i for i in range(1, len(keymap)) if layers_out.get(str(i))), None)
    if chosen is None and keymap:
        chosen = 0 if layers_out.get("0") else (1 if len(keymap) > 1 else 0)
    summary["layerIndex"] = chosen
    summary["layer"] = layers_out.get(str(chosen), []) if chosen is not None else []
    return summary
