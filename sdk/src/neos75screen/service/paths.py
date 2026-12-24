"""Where the service keeps its files, and its settings."""
from __future__ import annotations

import copy
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from ..live import library
from . import automation


def data_dir() -> Path:
    return library.default_config().parent


def remaining_reboot_silence(directory: Path | None = None) -> float:
    path = (directory or data_dir()) / "reboot_silence.json"
    try:
        until = json.loads(path.read_text(encoding="utf-8"))["until"]
    except FileNotFoundError:
        return 0.0
    return max(0.0, until - time.time())


def pages_file() -> Path:
    return data_dir() / "pages.json"


def settings_file() -> Path:
    return data_dir() / "settings.json"


def knobs_file() -> Path:
    """What the two knobs do (`knobmap`)."""
    return data_dir() / "knobs.json"


def discovery_file() -> Path:
    """Written by a running service: {"port", "token", "pid", "fake"}."""
    return data_dir() / "service.json"


def cache_dir() -> Path:
    if override := os.environ.get("NEOS75_HOME"):
        return Path(override) / "previews"
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
    return base / "neos75screen" / "previews"


def state_dir(home: Path, log=None) -> Path:
    """Move durable state out of the disposable preview cache once, retaining originals for rollback."""
    from ..live._provider_util import read_json_file, write_json_atomic

    dest = home / "state"
    marker = dest / ".imported-v1"
    if home != data_dir() or marker.exists():
        return dest
    for name in ("widget_state.json", "timer_state.json", "radio_state.json"):
        source, target = cache_dir() / name, dest / name
        if target.exists() or not source.is_file() or source.is_symlink():
            continue
        data = read_json_file(source, log=log, label=name)
        if data is not None and not write_json_atomic(target, data, log=log, label=name):
            return dest
    write_json_atomic(marker, {"version": 1}, log=log)
    return dest


def _upgrade_shortcuts(raw):
    """Convert previous saved files only. No legacy API or parallel runtime."""
    config = raw.setdefault("automation", {})
    if not isinstance(config, dict) or "shortcuts" in config:
        return
    shortcuts = []
    for old in config.pop("rules", []):
        step = {"action": old.get("effect", "page"), "target": old.get("target", "")}
        if old.get("op") == "event" or step["action"] == "banner":
            step["seconds"] = old.get("duration", 5)
        shortcuts.append({"enabled": old.get("enabled", True), "steps": [step],
                          "trigger": {k: old[k] for k in automation.TRIGGER if k in old}})
    if old := raw.pop("standby", None):
        item = automation.standby_shortcut()
        item["enabled"] = old.get("enabled", False)
        config.setdefault("enabled", item["enabled"])
        mode, scene = old.get("mode", "off"), old.get("scene", "aquarium")
        trigger = old.get("trigger", "either")
        item["trigger"]["field"] = {"lock": "locked", "display": "display_off", "either": "inactive",
                                    "idle": "idle_quiet" if old.get("keep_media", True) else "idle"}[trigger]
        minutes, off = old.get("minutes", 5), old.get("off_minutes", 15)
        if trigger == "idle":
            item["trigger"].update(op="gte", value=str(60 * (off if mode == "off" else minutes)))
        if mode != "off":
            target = scene[5:] if scene.startswith("page:") else "neos_" + scene
            if scene == "aquarium":
                target += f"?water={old.get('water', 'coral')}&clock={int(old.get('clock', True))}"
            elif scene == "rain":
                target += "?ink=" + old.get("ink", "green")
            item["steps"] = [{"action": "saver", "target": target}]
            if mode == "both":
                wait = off - minutes if trigger == "idle" else old.get("duration", 5)
                item["steps"].extend([{"action": "wait", "seconds": wait * 60}, {"action": "off"}])
        shortcuts.insert(0, item)
    config["shortcuts"] = shortcuts


@dataclass
class Settings:
    """Service settings (`settings.json`); unknown keys are ignored, missing keys take the defaults."""

    run_on_start: bool = True          # start the widget runner when the service starts
    interval: float = 1.0              # idle polling interval for pages without `data-fps`
    quality: int = 88                  # JPEG quality of the frames sent to the screen
    extra_dirs: list[str] = field(default_factory=list)   # more widget folders (shown in the library)
    feed_grants: dict[str, list[str]] = field(default_factory=dict)  # explicit feed permissions for custom pages
    capabilities: dict[str, dict[str, Any]] = field(default_factory=dict)  # per-capability provider configs
    automation: dict[str, Any] = field(default_factory=lambda: automation.validate({}))
    transfer_mode: str = "auto"
    skip_stock_pages: bool = False     # cycle only the selected widgets while the service owns the screen
    wired_sleep_enabled: bool = False  # desktop executes the vendor sleep timer while wired (see wired_sleep.py)

    @classmethod
    def load(cls, path: Path | None = None) -> Settings:
        path = path or settings_file()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if isinstance(raw, dict):
            _upgrade_shortcuts(raw)
        return cls().update(raw if isinstance(raw, dict) else {})

    def update(self, changes: dict) -> Settings:
        """Apply known keys with type checks; raises ValueError for a bad value."""
        if "standby" in changes:
            raise ValueError("请通过 automation.shortcuts 设置屏保与息屏")
        known = {f.name: f for f in fields(self)}
        for key, value in changes.items():
            if key not in known:
                continue
            current = getattr(self, key)
            if isinstance(current, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be true or false")
            elif isinstance(current, (int, float)):
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{key} must be a number")
                value = type(current)(value)
            elif isinstance(current, list):
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValueError(f"{key} must be a list of strings")
            elif key == "transfer_mode":
                if value not in ("auto", "concurrent", "serial", "standard"):
                    raise ValueError("transfer_mode must be auto, concurrent, serial or standard")
            elif key == "automation":
                value = automation.validate(value, current)
            elif key == "capabilities":
                if (not isinstance(value, dict)
                        or not all(isinstance(k, str) and isinstance(v, dict)
                                   for k, v in value.items())):
                    raise ValueError(f"{key} must map strings to objects")
                value = {k: copy.deepcopy(v) for k, v in value.items()}
            elif isinstance(current, dict):
                if (not isinstance(value, dict)
                        or not all(isinstance(k, str) and isinstance(v, list)
                                   and all(isinstance(item, str) for item in v)
                                   for k, v in value.items())):
                    raise ValueError(f"{key} must map strings to lists of strings")
                value = {k: list(v) for k, v in value.items()}
            setattr(self, key, value)
        if not 0.05 <= self.interval <= 60:
            raise ValueError("interval must be 0.05..60 seconds")
        if not 30 <= self.quality <= 95:
            raise ValueError("quality must be 30..95")
        return self

    def save(self, path: Path | None = None) -> None:
        path = path or settings_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def dirs(self) -> list[Path]:
        return [Path(d) for d in self.extra_dirs]
