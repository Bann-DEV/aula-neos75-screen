"""Scoped data links for managed services and externally paired programs."""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from ..live import feeds, plugins
from ..live._provider_util import read_json_file, write_json_atomic

PAIR_SECONDS = 120
LEASE_SECONDS = 10
MAX_LINKS = 32
MAX_ACTIONS = 32


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass
class Link:
    name: str
    digest: str
    managed: bool = False
    exports: tuple[str, ...] = ()
    seen: float | None = None
    events: deque = field(default_factory=deque)
    sequence: int = 0
    epoch: str = field(default_factory=lambda: secrets.token_hex(8))


def export_topic(key, capability):
    return f"companion:{key}:{capability}"


class Companions:
    """One credential per standalone HTML path or declared bundle service. Data and pending actions live only in RAM."""

    def __init__(self, hub: feeds.FeedHub, path: Path, *, now=time.monotonic, on_change=lambda: None) -> None:
        self.hub = hub
        self.path = path
        self.now = now
        self.on_change = on_change
        self.page = None
        self.lock = threading.RLock()
        self.links: dict[str, Link] = {}
        self.pending: dict[str, tuple[str, str, float]] = {}
        self.visible: str | None = None
        self.readers: set[str] = set()
        self.watchers: set[str] = set()
        self.page_services: set[str] = set()
        self.cycle_options = {}
        self._retiring: set[str] = set()
        self.demand_changed = threading.Event()
        self.options: dict[str, str] = {}
        saved = read_json_file(path)
        if isinstance(saved, dict):
            for key, row in saved.items():
                if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("name", "digest")):
                    self.links[key] = Link(row["name"], row["digest"])

    def _save(self, links: dict[str, Link]) -> None:
        data = {k: {"name": v.name, "digest": v.digest} for k, v in links.items() if not v.managed}
        if not write_json_atomic(self.path, data):
            raise ValueError("无法保存页面配对，请检查应用数据目录")
        self.links = links

    def attach(self, key: str, name: str, exports=()) -> str:
        """Issue a process-lifetime credential. Never persist or expose it to the renderer."""
        with self.lock:
            if key not in self.links and len(self.links.keys() | self.pending.keys()) >= MAX_LINKS:
                raise ValueError("运行中的服务过多，请先停止不用的服务")
            self.pending.pop(key, None)
            if key in self.links and not self.links[key].managed:
                self.revoke(key)
            token = secrets.token_urlsafe(32)
            self.links[key] = Link(name, _digest(token), managed=True, exports=tuple(exports))
            return token

    def detach(self, key: str) -> None:
        with self.lock:
            self._retiring.discard(key)
            if key in self.links and self.links[key].managed:
                link = self.links.pop(key)
                self._clear(key, link)

    def _clear(self, key, link, state="empty"):
        self.hub.clear_provider("companion:" + key, state=state)
        for capability in link.exports:
            self.hub.clear_provider(export_topic(key, capability), state=state)

    def online(self, key: str) -> bool:
        with self.lock:
            link = self.links.get(key)
            return bool(link and link.seen is not None and self.now() - link.seen < LEASE_SECONDS)

    def begin(self, page: Path, port: int) -> dict:
        if not page.is_file() or not feeds.has_companion(page):
            raise ValueError("页面没有声明配套服务")
        with self.lock:
            self.expire()
            key = feeds.companion_id(page)
            if len(self.links.keys() | self.pending.keys() | {key}) > MAX_LINKS:
                raise ValueError("配套服务已满，请先断开不用的服务")
            code = secrets.token_hex(8)
            service = plugins.binding(page)
            if service and service.get("runtime"):
                raise ValueError("此服务由应用托管，无需配对")
            name = f"{page.parent.name} · {service['name']}" if service else page.stem
            self.pending[key] = (name, _digest(code), self.now() + PAIR_SECONDS)
            return {"id": key, "code": f"{port}-{code}", "expires_in": PAIR_SECONDS}

    def connect(self, code: str) -> dict:
        with self.lock:
            self.expire()
            for key, (name, digest, _) in self.pending.items():
                if secrets.compare_digest(digest, _digest(code)):
                    token = secrets.token_urlsafe(32)
                    self._save({**self.links, key: Link(name, _digest(token))})
                    del self.pending[key]
                    self.hub.clear_provider("companion:" + key)
                    self.on_change()
                    return {"v": 1, "token": token, "name": name}
        raise PermissionError("配对码无效或已过期")

    def revoke(self, key: str) -> dict:
        with self.lock:
            if key in self.links and self.links[key].managed:
                raise ValueError("请从插件设置中停止托管服务")
            if key in self.links:
                self._save({k: v for k, v in self.links.items() if k != key})
                self.hub.clear_provider("companion:" + key)
            self.pending.pop(key, None)
            self.on_change()
            return {"ok": True}

    def expire(self) -> None:
        with self.lock:
            now = self.now()
            self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
            for key, link in self.links.items():
                if link.seen is not None and now - link.seen >= LEASE_SECONDS:
                    link.seen = None
                    link.events.clear()
                    self._clear(key, link, state="stale")
                    self.on_change()

    def status(self) -> dict:
        with self.lock:
            self.expire()
            return {"links": [{"id": k, "name": v.name, "online": v.seen is not None,
                               "visible": k == self.visible}
                              for k, v in self.links.items() if not v.managed]}

    def watch(self, readers):
        """A rule is another consumer. It never receives the foreground page's options or actions."""
        with self.lock:
            if self.watchers != readers:
                self.watchers = set(readers)
                self._notify_demand()

    def set_page_services(self, services, cycle_options=None):
        with self.lock:
            self.cycle_options = cycle_options or {}
            if self.page_services != services:
                self.page_services = set(services)
                self._notify_demand()

    def _notify_demand(self):
        # Removing and immediately re-adding a page can coalesce into a single
        # wake-up. The previous process must still exit before its replacement.
        wanted = self.page_services | self.watchers
        self._retiring.update(key for key, link in self.links.items() if link.managed and key not in wanted)
        self.demand_changed.set()

    def worker_changes(self):
        with self.lock:
            self.demand_changed.clear()
            wanted = self.page_services | self.watchers
            return wanted, wanted - self._retiring

    def demand(self):
        with self.lock:
            return self.page_services | self.watchers

    def foreground(self, key: str | None, options: dict[str, str], page: str | None = None, *, readers=()) -> None:
        with self.lock:
            self.visible = key
            self.readers = set(readers)
            self.page = page
            self.options = options

    def dispatch(self, key: str, action: str) -> dict:
        with self.lock:
            self.expire()
            link = self.links.get(key)
            if not link or self.visible != key or link.seen is None:
                raise ValueError("配套服务未连接")
            if len(link.events) >= MAX_ACTIONS:
                raise ValueError("配套服务暂未响应")
            link.sequence += 1
            event = {"seq": link.sequence, "action": action}
            if self.page:
                event["page"] = self.page
            link.events.append(event)
            return {"queued": link.sequence}

    def sync(self, token: str, body: dict) -> dict:
        with self.lock:
            self.expire()
            digest = _digest(token)
            key = next((k for k, v in self.links.items() if secrets.compare_digest(digest, v.digest)), None)
            if not key:
                raise PermissionError("配对已失效，请重新配对")
            link = self.links[key]
            if set(body) - {"ack", "epoch", "data", "outputs"}:
                raise ValueError("不支持的同步字段")
            ack = body.get("ack", 0)
            if type(ack) is not int or ack < 0:
                raise ValueError("ack 必须是非负整数")
            topic = "companion:" + key
            self.hub.check_rate(topic)
            outputs = body.get("outputs", {})
            if not isinstance(outputs, dict) or not outputs.keys() <= set(link.exports):
                raise ValueError("服务未声明此输出能力")
            values = {name: feeds.validate_custom_payload({"data": value})["value"] for name, value in outputs.items()}
            if "data" in body:
                parsed = feeds.validate_custom_payload({"data": body["data"]})
                self.hub.publish_provider(topic, parsed["value"])
                if len(link.exports) == 1:
                    values.setdefault(link.exports[0], parsed["value"])
            for name, value in values.items():
                self.hub.publish_provider(export_topic(key, name), value)
            if body.get("epoch") == link.epoch and ack <= link.sequence:
                while link.events and link.events[0]["seq"] <= ack:
                    link.events.popleft()
            if link.seen is None and not link.managed:
                self.on_change()
            link.seen = self.now()
            visible = self.visible == key
            background = link.managed and key in self.watchers and not visible
            return {"v": 1, "epoch": link.epoch, "visible": visible or key in self.readers or key in self.watchers,
                    **({"cycle_options": self.cycle_options.get(key)} if background else {}),
                    "page": self.page if visible else None,
                    "options": self.options if visible else {}, "actions": list(link.events)}
