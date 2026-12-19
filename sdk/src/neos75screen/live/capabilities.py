"""Generalized capability and live feed provider platform.

Provides `FeedProvider`, `PollingFeedProvider`, and `ProviderManager` so built-in and
optional data sources stay demand-driven, validated, privacy-scoped, and isolated from
the widget runner.
"""
from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._provider_util import validate_config_keys
from .feeds import FeedHub


MAX_NAMESPACE_BYTES = 16 * 1024


class StateError(ValueError):
    """Validation error shared by the state API and its provider."""

    status: int = 400


class CapabilityOfflineError(ValueError):
    """Raised when a control action targets a provider/topic whose page is not in the knob cycle."""

    status: int = 409


class FeedProvider:
    """Base class for demand-driven live feed providers managed by `ProviderManager`."""

    name: str = ""
    title: str = ""
    description: str = ""
    topic_prefix: str = ""
    exact_topic: bool = False
    opt_in: bool = False
    privacy_sensitive: bool = False

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        cycle_scoped: bool = False,
    ) -> None:
        self.hub = hub
        self.cache_root = cache_root
        self.log: Callable[[str], None] = log or (lambda _msg: None)
        self._lock = threading.RLock()
        self._config: dict[str, Any] = self.default_config()
        self._active_keys: set[str] = set()
        self._cycle_enforced: bool = bool(cycle_scoped)
        self._cycle_keys: set[str] = set()
        self._state: str = "disabled" if not self._config.get("enabled", True) else "idle"
        self._error: str | None = None
        self._on_schedule_change: Callable[[], None] | None = None

    def set_schedule_notifier(self, callback: Callable[[], None] | None) -> None:
        with self._lock:
            self._on_schedule_change = callback

    def _notify_schedule(self) -> None:
        with self._lock:
            cb = self._on_schedule_change
        if cb is not None:
            cb()

    def _is_enabled_locked(self) -> bool:
        return bool(self._config.get("enabled", not self.opt_in))

    def _in_cycle_locked(self) -> bool:
        return (not self._cycle_enforced) or bool(self._cycle_keys)

    def _matched_keys(self, keys: set[str] | None) -> set[str]:
        return {k for k in (keys or ()) if self.matches(k)}

    def _sync_cycle_locked(self, cycle_keys: set[str] | None) -> tuple[bool, set[str], set[str]]:
        self._cycle_enforced = True
        prev_cycle = set(self._cycle_keys)
        if not self._is_enabled_locked():
            self._cycle_keys = set()
            self._active_keys = set()
            self._state = "disabled"
            return False, prev_cycle, set()
        matched = self._matched_keys(cycle_keys)
        self._cycle_keys = matched
        self._active_keys &= matched
        if not matched and self._state not in ("disabled", "error"):
            self._state = "idle"
        return True, prev_cycle, matched

    def _sync_active_locked(
        self,
        active_keys: set[str] | None,
        *,
        keep_when_disabled: bool = False,
    ) -> tuple[bool, set[str], set[str]]:
        prev_active = set(self._active_keys)
        matched = self._matched_keys(active_keys)
        if self._cycle_enforced:
            matched &= self._cycle_keys
        if not self._is_enabled_locked():
            self._active_keys = matched if keep_when_disabled else set()
            self._state = "disabled"
            return False, prev_active, set()
        self._active_keys = matched
        if not matched and self._state not in ("disabled", "error"):
            self._state = "idle"
        return True, prev_active, matched

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._is_enabled_locked()

    @property
    def in_cycle(self) -> bool:
        with self._lock:
            return self._in_cycle_locked()

    def default_config(self) -> dict[str, Any]:
        return {"enabled": not self.opt_in}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        return validate_config_keys(raw, self.default_config())

    def public_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(dict(config))

    def current_config(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def matches(self, source_key: str) -> bool:
        if not self.topic_prefix or not isinstance(source_key, str):
            return False
        if self.exact_topic:
            return source_key == self.topic_prefix
        return source_key == self.topic_prefix or source_key.startswith(self.topic_prefix + ":")

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        with self._lock:
            self._config = dict(validated)
            if not self._is_enabled_locked():
                self._state = "disabled"
                self._error = None
            elif self._state == "disabled":
                self._state = "idle"

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        """Synchronize the authorized topics declared by pages currently in the knob cycle."""
        with self._lock:
            self._sync_cycle_locked(cycle_keys)

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        with self._lock:
            self._sync_active_locked(active_keys)

    def refresh(self) -> None:
        """Trigger an immediate refresh if enabled and supported by this provider."""

    def clear(self) -> None:
        """Clear any cached or accumulated state held by this provider."""

    def invoke(self, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Handle a named control action on this provider."""
        raise ValueError(f"{self.name} 不支持动作 {action!r}")

    def apply_page_options(self, options: Mapping[str, str]) -> None:
        """Optional hook called when an active page controlled by this provider has query options."""

    def next_wake_at(self) -> float | None:
        """Monotonic timestamp when `ProviderManager` should call `on_wake()`, or None."""
        return None

    def on_wake(self) -> None:
        """Called by `ProviderManager`'s background scheduler when `now() >= next_wake_at()`."""

    def status(self) -> dict[str, Any]:
        with self._lock:
            cfg = copy.deepcopy(self._config)
            active = sorted(self._active_keys)
            in_cycle = self._in_cycle_locked()
            state = self._state
            error = self._error
        enabled = bool(cfg.get("enabled", not self.opt_in))
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "topic_prefix": self.topic_prefix,
            "enabled": enabled,
            "opt_in": bool(self.opt_in),
            "privacy_sensitive": bool(self.privacy_sensitive),
            "in_cycle": in_cycle,
            "state": state,
            "active_keys": active if enabled else [],
            "config": self.public_config(cfg),
            "error": error,
        }

    def close(self) -> None:
        """Stop any background worker threads or handles held by this provider."""


class DesktopProvider(FeedProvider):
    """A desktop session belongs to its control page, even when the page is hidden."""

    def require_online(self) -> None:
        if not self.in_cycle:
            raise CapabilityOfflineError(f"请先将{self.title}加入旋钮循环")

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        with self._lock:
            was_online = self._in_cycle_locked()
            _, _, matched = self._sync_cycle_locked(cycle_keys)
            if was_online != bool(matched):
                self._cycle_changed_locked(bool(matched))

    def _cycle_changed_locked(self, online: bool) -> None:
        raise NotImplementedError

    def close(self) -> None:
        self.sync_cycle_topics(set())


class PollingFeedProvider(FeedProvider):
    """FeedProvider base managing a single demand-driven daemon polling thread."""

    _worker_name: str = "neos75-provider"
    _worker_max_wait: float = 60.0

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        cycle_scoped: bool = False,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log, cycle_scoped=cycle_scoped)
        self._now = now
        self._wall = wall
        self._io_lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._generation = 0

    def _worker_should_run_locked(self) -> bool:
        return not self._closed and self._is_enabled_locked() and bool(self._active_keys)

    def _worker_step(self) -> None:
        raise NotImplementedError

    def _worker_next_wait_locked(self) -> float:
        return self._worker_max_wait

    def _ensure_worker_locked(self) -> None:
        if self._closed or (self._thread is not None and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._worker_loop, name=self._worker_name, daemon=True)
        self._thread.start()

    def _worker_loop(self) -> None:
        try:
            while True:
                self._wake.clear()
                with self._lock:
                    if not self._worker_should_run_locked():
                        return
                self._worker_step()
                with self._lock:
                    if not self._worker_should_run_locked():
                        return
                    wait_s = max(0.05, min(self._worker_max_wait, float(self._worker_next_wait_locked())))
                self._wake.wait(timeout=wait_s)
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active_keys.clear()
            thread = self._thread
        self._wake.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            if self._thread is thread:
                self._thread = None


class ProviderManager:
    """Registry and lifecycle coordinator for `FeedProvider` instances."""

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        now: Callable[[], float] = time.monotonic,
        cycle_scoped: bool = False,
    ) -> None:
        self.hub = hub
        self.cache_root = cache_root
        self.log: Callable[[str], None] = log or (lambda _msg: None)
        self._now: Callable[[], float] = now
        self._lock = threading.RLock()
        self._providers: dict[str, FeedProvider] = {}
        self._configs: dict[str, dict[str, Any]] = {}
        self._saved_configs: dict[str, dict[str, Any]] = {}
        self._cycle_enforced: bool = bool(cycle_scoped)
        self._cycle_source_keys: set[str] = set()
        self._provider_cycle: dict[str, set[str]] = {}
        self._active_source_keys: set[str] = set()
        self._provider_active: dict[str, set[str]] = {}
        self._demand_synced: bool = False
        self._last_media_track: dict[str, Any] | None = None
        self._sched_cv = threading.Condition()
        self._sched_gen = 0
        self._sched_closed = False
        self._sched_thread: threading.Thread | None = None

    def _safe_call(self, name: str, label: str, fn: Callable[..., Any], *args: Any) -> bool:
        try:
            fn(*args)
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"capability {name} {label} failed: {exc!r}")
            return False

    def _is_provider_enabled_locked(self, name: str, provider: FeedProvider) -> bool:
        return bool(self._configs.get(name, provider.default_config()).get("enabled", True))

    def _require_locked(self, name: str) -> FeedProvider:
        provider = self._providers.get(name)
        if provider is None:
            raise KeyError(name)
        return provider

    def register(self, provider: FeedProvider) -> FeedProvider:
        name = getattr(provider, "name", "")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("provider.name must be a non-empty string")
        with self._lock:
            if name in self._providers:
                raise ValueError(f"provider already registered: {name!r}")
            self._providers[name] = provider
            cfg = self._coerce_config(provider, self._saved_configs.get(name))
            self._configs[name] = cfg
            self._provider_cycle[name] = set()
            self._provider_active[name] = set()
            active_keys, cycle_keys, cycle_enforced = (
                set(self._active_source_keys), set(self._cycle_source_keys), self._cycle_enforced,
            )
        if hasattr(provider, "set_schedule_notifier"):
            provider.set_schedule_notifier(self.notify_schedule)
        self._apply_provider_state(name, provider, cfg, active_keys, cycle_keys, cycle_enforced)
        self.notify_schedule()
        return provider

    def unregister(self, name: str) -> None:
        with self._lock:
            provider = self._providers.pop(name, None)
            if provider is None:
                return
            self._provider_active.pop(name, None)
            self._provider_cycle.pop(name, None)
            self._configs.pop(name, None)
        provider.set_schedule_notifier(None)
        self._safe_call(name, "close", provider.close)
        self._clear_provider_topics(provider, state="empty")
        self.notify_schedule()

    def get(self, name: str) -> FeedProvider | None:
        with self._lock:
            return self._providers.get(name)

    def names(self) -> list[str]:
        with self._lock:
            return list(self._providers)

    def configs(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._configs)

    def _coerce_config(self, provider: FeedProvider, raw: Mapping[str, Any] | None) -> dict[str, Any]:
        defaults = provider.default_config()
        if not isinstance(raw, Mapping):
            return provider.validate_config(defaults)
        try:
            return provider.validate_config({**defaults, **raw})
        except ValueError as exc:
            self.log(f"capability {provider.name} saved config invalid ({exc}); falling back to defaults")
            try:
                return provider.validate_config({**defaults, **{k: v for k, v in raw.items() if k in defaults}})
            except ValueError:
                return provider.validate_config(defaults)

    def _clear_provider_topics(self, provider: FeedProvider, *, state: str) -> None:
        defaults = (provider.topic_prefix,) if provider.topic_prefix else ()
        with self._lock:
            extra = tuple(k for k in (self._active_source_keys | self._cycle_source_keys) if provider.matches(k))
        self.hub.clear_matching(provider.matches, state=state, default_topics=(*defaults, *extra))

    @staticmethod
    def _match_keys(
        provider: FeedProvider,
        enabled: bool,
        active_keys: set[str],
        cycle_keys: set[str],
        cycle_enforced: bool,
    ) -> tuple[set[str], set[str]]:
        if not enabled:
            return set(), set()
        matched_cycle = {k for k in cycle_keys if provider.matches(k)} if cycle_enforced else set()
        matched_active = {
            k for k in active_keys if provider.matches(k) and (not cycle_enforced or k in matched_cycle)
        }
        return matched_cycle, matched_active

    def _apply_provider_state(
        self,
        name: str,
        provider: FeedProvider,
        cfg: Mapping[str, Any],
        active_source_keys: set[str],
        cycle_source_keys: set[str] | None = None,
        cycle_enforced: bool | None = None,
    ) -> None:
        enabled = bool(cfg.get("enabled", True))
        if cycle_enforced is None or cycle_source_keys is None:
            with self._lock:
                cycle_enforced = self._cycle_enforced if cycle_enforced is None else cycle_enforced
                cycle_source_keys = set(self._cycle_source_keys) if cycle_source_keys is None else cycle_source_keys
        self._safe_call(name, "configure", provider.configure, dict(cfg))
        if not enabled:
            with self._lock:
                self._provider_cycle[name] = set()
                self._provider_active[name] = set()
            if cycle_enforced and hasattr(provider, "sync_cycle_topics"):
                self._safe_call(name, "cycle sync", provider.sync_cycle_topics, set())
            self._safe_call(name, "sync", provider.sync_subscriptions, set())
            self._clear_provider_topics(provider, state="disabled")
            return

        if provider.topic_prefix and self.hub.get(provider.topic_prefix).get("state") == "disabled":
            self._clear_provider_topics(provider, state="empty")

        matched_cycle, matched = self._match_keys(provider, True, active_source_keys, cycle_source_keys, cycle_enforced)
        with self._lock:
            prev_cycle = set(self._provider_cycle.get(name, set()))
            prev = set(self._provider_active.get(name, set()))
            self._provider_cycle[name] = set(matched_cycle)
            self._provider_active[name] = set(matched)
            track = copy.deepcopy(self._last_media_track) if self._last_media_track is not None else None
        if cycle_enforced and hasattr(provider, "sync_cycle_topics"):
            self._safe_call(name, "cycle sync", provider.sync_cycle_topics, matched_cycle)
        self._safe_call(name, "sync", provider.sync_subscriptions, matched)
        if track is not None and ((matched and not prev) or (cycle_enforced and matched_cycle and not prev_cycle)):
            self._forward_media_track(name, provider, track)

    def configure_all(self, configs: Mapping[str, Mapping[str, Any]] | None) -> None:
        incoming = configs if isinstance(configs, Mapping) else {}
        with self._lock:
            self._saved_configs = {
                str(k): copy.deepcopy(dict(v))
                for k, v in incoming.items()
                if isinstance(k, str) and isinstance(v, Mapping)
            }
            items = list(self._providers.items())
            active_keys, cycle_keys, cycle_enforced = (
                set(self._active_source_keys), set(self._cycle_source_keys), self._cycle_enforced,
            )
        for name, provider in items:
            cfg = self._coerce_config(provider, self._saved_configs.get(name))
            with self._lock:
                self._configs[name] = cfg
            self._apply_provider_state(name, provider, cfg, active_keys, cycle_keys, cycle_enforced)
        self.notify_schedule()

    def validate_configs(self, configs: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        if not isinstance(configs, Mapping):
            raise ValueError("capabilities must map strings to objects")
        with self._lock:
            providers = dict(self._providers)
            current = copy.deepcopy(self._configs)
        out: dict[str, dict[str, Any]] = {}
        for name, raw in configs.items():
            if not isinstance(name, str) or not isinstance(raw, Mapping):
                raise ValueError("capabilities must map strings to objects")
            provider = providers.get(name)
            out[name] = (
                copy.deepcopy(dict(raw))
                if provider is None
                else provider.validate_config({**current.get(name, provider.default_config()), **raw})
            )
        return out

    def sync_provider_config(self, name: str) -> None:
        with self._lock:
            provider = self._providers.get(name)
            live = provider.current_config() if provider is not None and hasattr(provider, "current_config") else None
            if provider is None or not isinstance(live, Mapping):
                return
            try:
                self._configs[name] = copy.deepcopy(provider.validate_config(live))
            except ValueError:
                return

    def update_config(self, name: str, partial: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(partial, Mapping):
            raise ValueError("配置必须是对象")
        with self._lock:
            provider = self._require_locked(name)
            base = copy.deepcopy(self._configs.get(name, provider.default_config()))
            if hasattr(provider, "current_config"):
                live = provider.current_config()
                if isinstance(live, Mapping):
                    base.update(live)
            validated = provider.validate_config({**base, **partial})
            self._configs[name] = copy.deepcopy(validated)
            self._saved_configs[name] = copy.deepcopy(validated)
            active_keys, cycle_keys, cycle_enforced = (
                set(self._active_source_keys), set(self._cycle_source_keys), self._cycle_enforced,
            )
        self._apply_provider_state(name, provider, validated, active_keys, cycle_keys, cycle_enforced)
        self.notify_schedule()
        return provider.status()

    def sync_cycle_topics(self, cycle_source_keys: set[str]) -> list[str]:
        """Synchronize authorized topics belonging to pages currently in the knob cycle."""
        keys = set(cycle_source_keys)
        with self._lock:
            self._cycle_enforced = True
            self._cycle_source_keys = keys
            active_keys = set(self._active_source_keys)
            items = [(n, p, self._is_provider_enabled_locked(n, p)) for n, p in self._providers.items()]
            track = copy.deepcopy(self._last_media_track) if self._last_media_track is not None else None
        changed: list[str] = []
        for name, provider, enabled in items:
            before = provider.status()
            matched_cycle, matched_active = self._match_keys(provider, enabled, active_keys, keys, True)
            with self._lock:
                prev_cycle = set(self._provider_cycle.get(name, set()))
                prev_active = set(self._provider_active.get(name, set()))
                self._provider_cycle[name] = set(matched_cycle)
                self._provider_active[name] = set(matched_active)
            if hasattr(provider, "sync_cycle_topics"):
                self._safe_call(name, "cycle sync", provider.sync_cycle_topics, matched_cycle)
            if matched_active != prev_active or (not matched_cycle and prev_active):
                self._safe_call(name, "sync", provider.sync_subscriptions, matched_active)
            if enabled and matched_cycle and not prev_cycle and track is not None:
                self._forward_media_track(name, provider, track)
            if provider.status() != before:
                changed.append(name)
        self.notify_schedule()
        return changed

    def sync_demand(self, active_source_keys: set[str]) -> None:
        keys = set(active_source_keys)
        with self._lock:
            self._demand_synced = True
            self._active_source_keys = keys
            cycle_enforced, cycle_keys = self._cycle_enforced, set(self._cycle_source_keys)
            items = [(n, p, self._is_provider_enabled_locked(n, p)) for n, p in self._providers.items()]
            track = copy.deepcopy(self._last_media_track) if self._last_media_track is not None else None
        for name, provider, enabled in items:
            _, matched = self._match_keys(provider, enabled, keys, cycle_keys, cycle_enforced)
            with self._lock:
                prev = set(self._provider_active.get(name, set()))
                self._provider_active[name] = set(matched)
            self._safe_call(name, "sync", provider.sync_subscriptions, matched)
            if enabled and matched and not prev and track is not None:
                self._forward_media_track(name, provider, track)
        self.notify_schedule()

    def refresh(self, name: str) -> dict[str, Any]:
        with self._lock:
            provider = self._require_locked(name)
            enabled = self._is_provider_enabled_locked(name, provider)
        if enabled:
            provider.refresh()
            self.notify_schedule()
        return provider.status()

    def clear(self, name: str) -> dict[str, Any]:
        with self._lock:
            provider = self._require_locked(name)
        provider.clear()
        self.notify_schedule()
        return provider.status()

    def invoke(
        self,
        name: str,
        action: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(action, str) or not action.strip():
            raise ValueError("action 必须是非空字符串")
        if params is not None and not isinstance(params, Mapping):
            raise ValueError("params 必须是对象")
        clean_action = action.strip()
        with self._lock:
            provider = self._require_locked(name)
            enabled = self._is_provider_enabled_locked(name, provider)
            cycle_blocked = (
                self._cycle_enforced
                and clean_action.lower() != "clear"
                and not self._provider_cycle.get(name)
            )
        if not enabled:
            raise ValueError(f"能力 {name} 当前未启用")
        if cycle_blocked:
            raise CapabilityOfflineError(f"能力 {name} 对应的页面未在旋钮循环中，已处于离线状态")
        result = provider.invoke(clean_action, dict(params) if params is not None else None)
        self.sync_provider_config(name)
        self.notify_schedule()
        return {
            "ok": True,
            "name": name,
            "action": clean_action,
            "result": copy.deepcopy(result) if isinstance(result, Mapping) else result,
            "capability": provider.status(),
        }

    def notify_schedule(self) -> None:
        with self._sched_cv:
            if self._sched_closed:
                return
            self._sched_gen += 1
            if self._sched_thread is None or not self._sched_thread.is_alive():
                self._sched_thread = threading.Thread(
                    target=self._scheduler_loop, name="neos75-cap-sched", daemon=True,
                )
                self._sched_thread.start()
            self._sched_cv.notify_all()

    def _collect_schedule(self) -> tuple[list[tuple[str, FeedProvider]], float | None]:
        with self._lock:
            cycle_enforced = self._cycle_enforced
            items = [
                (n, p)
                for n, p in self._providers.items()
                if self._is_provider_enabled_locked(n, p)
                and (not cycle_enforced or bool(self._provider_cycle.get(n)))
            ]
        due: list[tuple[str, FeedProvider]] = []
        next_at: float | None = None
        for name, provider in items:
            try:
                wake = provider.next_wake_at()
            except Exception as exc:  # noqa: BLE001
                self.log(f"capability {name} next_wake_at failed: {exc!r}")
                continue
            if wake is None:
                continue
            # Sample `self._now()` after `next_wake_at()` so exact-boundary wakes never miss.
            if wake <= self._now():
                due.append((name, provider))
            elif next_at is None or wake < next_at:
                next_at = wake
        return due, next_at

    def process_due_wakes(self) -> list[str]:
        due, _ = self._collect_schedule()
        fired = [name for name, p in due if self._safe_call(name, "on_wake", p.on_wake)]
        if fired:
            self.notify_schedule()
        return fired

    def _scheduler_loop(self) -> None:
        while True:
            with self._sched_cv:
                if self._sched_closed:
                    return
                gen = self._sched_gen
            due, next_at = self._collect_schedule()
            if due:
                had_error = any(not self._safe_call(name, "on_wake", p.on_wake) for name, p in due)
                if had_error:
                    with self._sched_cv:
                        if self._sched_closed:
                            return
                        if self._sched_gen == gen:
                            self._sched_cv.wait(timeout=0.25)
                continue
            with self._sched_cv:
                if self._sched_closed:
                    return
                if self._sched_gen != gen:
                    continue
                if next_at is None:
                    self._sched_cv.wait()
                else:
                    wait_s = max(0.0, next_at - self._now())
                    if wait_s > 0.0:
                        self._sched_cv.wait(timeout=wait_s)

    def list_status(self) -> list[dict[str, Any]]:
        with self._lock:
            providers = list(self._providers.values())
        return [p.status() for p in providers]

    def privacy_sensitive_topics(self) -> set[str]:
        with self._lock:
            return {p.topic_prefix for p in self._providers.values() if p.privacy_sensitive and p.topic_prefix}

    def _forward_media_track(self, name: str, provider: FeedProvider, track_info: dict[str, Any] | None) -> None:
        handler = getattr(provider, "on_media_track", None)
        if callable(handler):
            self._safe_call(name, "media hook", handler, copy.deepcopy(track_info) if track_info is not None else None)

    def on_media_track(self, track_info: dict[str, Any] | None) -> None:
        snapshot = copy.deepcopy(track_info) if track_info is not None else None
        with self._lock:
            self._last_media_track = snapshot
            cycle_enforced, demand_synced = self._cycle_enforced, self._demand_synced
            items = [
                (n, p, self._is_provider_enabled_locked(n, p), bool(self._provider_cycle.get(n)), bool(self._provider_active.get(n)))
                for n, p in self._providers.items()
            ]
        for name, provider, enabled, in_cycle, is_active in items:
            if not enabled:
                continue
            if (cycle_enforced and not in_cycle) or (not cycle_enforced and demand_synced and not is_active):
                continue
            self._forward_media_track(name, provider, snapshot)

    def on_key_pulse(self) -> None:
        """Forward a strictly keyless pulse ONLY to an enabled and active `typing` provider."""
        with self._lock:
            provider = self._providers.get("typing")
            if (
                provider is None
                or not bool(self._configs.get("typing", {}).get("enabled", False))
                or (self._cycle_enforced and not self._provider_cycle.get("typing"))
                or not self._provider_active.get("typing")
            ):
                return
        handler = getattr(provider, "record_keypress", None) or getattr(provider, "on_key_pulse", None)
        if callable(handler):
            self._safe_call("typing", "pulse", handler)

    def close(self) -> None:
        with self._sched_cv:
            self._sched_closed = True
            self._sched_cv.notify_all()
            sched_thread = self._sched_thread
            self._sched_thread = None
        if sched_thread is not None and sched_thread is not threading.current_thread():
            sched_thread.join(timeout=2.0)
        with self._lock:
            items = list(self._providers.items())
            self._cycle_source_keys.clear()
            self._active_source_keys.clear()
            for name in self._provider_cycle:
                self._provider_cycle[name] = set()
            for name in self._provider_active:
                self._provider_active[name] = set()
        for name, provider in items:
            if hasattr(provider, "set_schedule_notifier"):
                provider.set_schedule_notifier(None)
            self._safe_call(name, "close", provider.close)
