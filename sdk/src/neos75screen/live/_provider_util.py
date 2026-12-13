"""Shared lightweight infrastructure for live feed providers.

Centralizes safe HTTP fetching, Windows-tolerant atomic JSON persistence, JSON safety
validation, numeric coercion, and demand-driven polling worker lifecycle so individual
providers focus strictly on their domain logic.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

USER_AGENT = "Neos75Screen/1.0 (+https://github.com/Tsukumi233/aula-neos75-screen)"


def finite_float(value: Any, fallback: float | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    val = float(value)
    return val if math.isfinite(val) else fallback


def clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, int(round(num))))


def validate_config_keys(raw: Any, defaults: Mapping[str, Any]) -> dict[str, Any]:
    """Validate that `raw` is a mapping with only known keys and an optional boolean `enabled`."""
    if not isinstance(raw, Mapping):
        raise ValueError("配置必须是对象")
    cfg = dict(defaults)
    unknown = sorted(str(k) for k in raw if k not in cfg)
    if unknown:
        raise ValueError(f"不支持的配置项：{', '.join(unknown)}")
    if "enabled" in raw:
        cfg["enabled"] = parse_bool(raw, "enabled", bool(cfg.get("enabled", True)))
    return cfg


def parse_bool(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    if key not in raw:
        return default
    val = raw[key]
    if not isinstance(val, bool):
        raise ValueError(f"{key} 必须是布尔值")
    return val


def parse_int(
    raw: Mapping[str, Any],
    key: str,
    default: int,
    *,
    lo: int | None = None,
    hi: int | None = None,
    label: str | None = None,
) -> int:
    if key not in raw:
        return default
    val = raw[key]
    name = label or key
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} 必须是整数")
    if (lo is not None and val < lo) or (hi is not None and val > hi):
        bounds = f"{lo} 到 {hi}" if lo is not None and hi is not None else (f">= {lo}" if lo is not None else f"<= {hi}")
        raise ValueError(f"{name} 必须在 {bounds} 之间")
    return val


def parse_str(
    raw: Mapping[str, Any],
    key: str,
    default: str,
    *,
    strip: bool = True,
    max_len: int | None = None,
    reject_newlines: bool = False,
    label: str | None = None,
) -> str:
    if key not in raw:
        return default
    val = raw[key]
    name = label or key
    if not isinstance(val, str):
        raise ValueError(f"{name} 必须是字符串")
    out = val.strip() if strip else val
    if reject_newlines and ("\r" in out or "\n" in out):
        raise ValueError(f"{name} 不能包含换行符")
    if max_len is not None and len(out) > max_len:
        raise ValueError(f"{name} 过长")
    return out


def parse_choice(
    raw: Mapping[str, Any],
    key: str,
    default: str,
    choices: tuple[str, ...] | set[str],
    *,
    lower: bool = True,
    label: str | None = None,
) -> str:
    if key not in raw:
        return default
    val = parse_str(raw, key, default, label=label)
    if lower:
        val = val.lower()
    if val not in choices:
        raise ValueError(f"不支持的 {label or key}：{val!r}")
    return val


def validate_json_value(
    value: Any,
    *,
    max_depth: int,
    error_cls: type[Exception] = ValueError,
    depth: int = 0,
    non_finite_msg: str = "数值不能是 NaN 或 Infinity",
    depth_msg: str | None = None,
    key_msg: str = "对象键必须是字符串",
    type_msg: str = "数据包含不支持的值类型",
) -> Any:
    """Recursively validate a JSON-serializable value against nesting and non-finite floats."""
    if depth > max_depth:
        raise error_cls(depth_msg or f"嵌套不能超过 {max_depth} 层")
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise error_cls(non_finite_msg)
        return value
    if isinstance(value, list):
        return [
            validate_json_value(
                item,
                max_depth=max_depth,
                error_cls=error_cls,
                depth=depth + 1,
                non_finite_msg=non_finite_msg,
                depth_msg=depth_msg,
                key_msg=key_msg,
                type_msg=type_msg,
            )
            for item in value
        ]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise error_cls(key_msg)
            out[key] = validate_json_value(
                item,
                max_depth=max_depth,
                error_cls=error_cls,
                depth=depth + 1,
                non_finite_msg=non_finite_msg,
                depth_msg=depth_msg,
                key_msg=key_msg,
                type_msg=type_msg,
            )
        return out
    raise error_cls(type_msg)


def http_get_bytes(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    accept: str = "*/*",
    error_cls: type[Exception] = RuntimeError,
    label: str = "网络",
    include_reason: bool = True,
) -> bytes:
    """Perform a bounded HTTP/HTTPS GET request with consistent timeout & error mapping."""
    if not url.startswith(("https://", "http://")):
        raise error_cls("仅支持 HTTP/HTTPS 请求")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise error_cls(f"{label}返回 HTTP {status}")
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise error_cls(f"{label}响应体积超限")
            return raw
    except urllib.error.HTTPError as exc:
        raise error_cls(f"{label}返回 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        msg = f"{label}请求失败：{exc.reason}" if include_reason else f"{label}网络请求失败"
        raise error_cls(msg) from (exc if include_reason else None)
    except TimeoutError as exc:
        raise error_cls(f"{label}请求超时") from (exc if include_reason else None)
    except OSError as exc:
        msg = f"{label}请求异常：{exc}" if include_reason else f"{label}读取异常"
        raise error_cls(msg) from (exc if include_reason else None)


def read_json_file(
    path: Path | None,
    *,
    log: Callable[[str], None] | None = None,
    label: str = "cache",
) -> Any | None:
    """Read and parse a JSON file, returning `None` on missing/corrupt files."""
    if path is None or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if log is not None:
            log(f"{label} load failed: {exc}")
        return None


def remove_file_quiet(path: Path | None) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def write_json_atomic(
    path: Path | None,
    data: Any,
    *,
    prefix: str = ".neos75.",
    allow_nan: bool = False,
    retries: int = 4,
    log: Callable[[str], None] | None = None,
    label: str = "cache",
) -> bool:
    """Atomically write JSON to `path` with brief Windows AV/rename retries."""
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, allow_nan=allow_nan)
        fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            for attempt in range(max(1, retries)):
                try:
                    os.replace(tmp_name, path)
                    break
                except PermissionError:
                    if attempt == retries - 1:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        return True
    except OSError as exc:
        if log is not None:
            log(f"{label} save failed: {exc}")
        return False
