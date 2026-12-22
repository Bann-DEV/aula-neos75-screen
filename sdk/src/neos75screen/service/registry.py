"""Resolve page requirements against immutable routing snapshots, outside the frame loop."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl

from ..live import contracts, distribution, feeds, library, plugins
from ..live._provider_util import read_json_file, write_json_atomic
from .companions import export_topic


@dataclass
class Plan:
    feeds: dict = field(default_factory=dict)
    frames: dict = field(default_factory=dict)
    readers: set = field(default_factory=set)
    services: set = field(default_factory=set)
    frame_topics: set = field(default_factory=set)
    dependencies: list = field(default_factory=list)


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    label: str
    plugin: str
    key: str
    fields: tuple
    running: bool


class Registry:
    def __init__(self, engine):
        self.engine = engine
        self.path = engine.state_dir / "plugin-sources.json"
        saved = read_json_file(self.path)
        self.choices = {k: v for k, v in saved.items() if isinstance(v, str)} if isinstance(saved, dict) else {}
        self.refresh({})

    def refresh(self, active):
        # Replaced atomically. Never take the supervisor lock from the render thread.
        pages = {path.resolve(): (None, contracts.declarations(path))
                 for path in distribution.library_pages(library.ROOT)}
        sources = {}
        for package in plugins.discover():
            uid = package["id"]
            folder = Path(package["folder"]).resolve()
            for page in package["pages"]:
                pages[folder / page["file"]] = (uid, page)
            for service in package["services"]:
                if service.get("runtime") != "python":
                    continue
                key = feeds.service_id(folder, service["id"])
                for cap in service.get("provides", ()):
                    fields = service.get("fields", {}).get(cap, ())
                    source = Source(uid + "/" + service["id"], package["name"] + " · " + service["name"],
                                    service["name"], uid, key, tuple(fields), cap in active.get(key, ()))
                    sources.setdefault(cap, []).append(source)
        for candidates in sources.values():
            candidates.sort(key=lambda s: s.id)
        self.snapshot = pages, sources

    def owner(self, path):
        return self.snapshot[0].get(path, (None,))[0]

    def choose(self, cap, source, consumer):
        contracts.validate(cap)
        pages, sources = self.snapshot
        if not isinstance(consumer, str) or not isinstance(source, str):
            raise ValueError("无效的数据源或页面")
        if consumer == "builtin":
            if cap not in contracts.BUILTINS or not contracts.BUILTINS[cap].replaceable:
                raise ValueError("不能替换此内置服务")
        elif not any(p.stem == consumer and cap in page.get("requires", []) + page.get("optional", [])
                     for p, (_, page) in pages.items()):
            raise ValueError("页面没有声明该能力")
        if source and source != "builtin" and not any(s.id == source for s in sources.get(cap, ())):
            raise ValueError("数据源未提供此能力")
        if source == "builtin" and (cap not in self.engine.providers.owners or contracts.BUILTINS[cap].host_only):
            raise ValueError("没有可选的内置数据源")
        key = consumer + ":" + cap
        updated = dict(self.choices)
        if source:
            updated[key] = source
        else:
            updated.pop(key, None)
        self._save(updated)

    def _save(self, updated):
        if not write_json_atomic(self.path, updated):
            raise ValueError("无法保存数据源选择")
        self.choices = updated

    def forget(self, uid):
        names = {p.stem for p, (owner, _) in self.snapshot[0].items() if owner == uid}
        self._save({k: v for k, v in self.choices.items() if k.partition(":")[0] not in names
                    and isinstance(v, str) and not v.startswith(uid + "/")})

    def resolve(self, widget, raw=""):
        plan = Plan()
        pages, sources = self.snapshot
        path = widget.path
        native = feeds.is_builtin_page(path)
        owner, page = pages.get(path, (None, {}))
        if page.get("service"):
            plan.services.add(feeds.service_id(path.parent, page["service"]))
        if native and path not in pages:
            page = contracts.declarations(path)
        attrs = library.page_attributes(path)
        opts = dict(parse_qsl(widget.query, keep_blank_values=True))
        policy = self.engine.feed_policy
        plan.feeds = policy.subscriptions(widget, raw or attrs.get("data-feeds"), opts)
        for cap in page.get("requires", []) + page.get("optional", []):
            system_owner = self.engine.providers.owners.get(cap)
            contract = contracts.BUILTINS.get(cap)
            builtin = contract if cap in self.engine.providers.owners else None
            name = cap.partition("@")[0]
            alias = contract.topic if native and contract else name
            default = self.choices.get("builtin:" + cap, "") if native else ""
            chosen = self.choices.get(path.stem + ":" + cap, default)
            candidates = sources.get(cap, ())
            # Never use installation order or process liveness to break a tie.
            matches = ([s for s in candidates if s.id == chosen] if chosen else
                       [s for s in candidates if s.plugin == owner])
            selected = matches[0] if len(matches) == 1 else None
            if selected:
                # Demand must be resolvable before the worker has started.
                plan.services.add(selected.key)
            ambiguous = len(matches) > 1
            allowed = False
            if builtin and not ambiguous:
                topic = builtin.source_topic(plan.feeds, opts)
                if native and cap == "page.state@1" and "state" not in plan.feeds:
                    # A built-in page's own state cannot be redirected by URL parameters.
                    topic = "state:" + widget.stem
                allowed = native or (not builtin.host_only and (
                    builtin.transport == "frame" or chosen == "builtin" or policy.is_authorized(widget, topic)
                ))
                provider = self.engine.capabilities.get(builtin.topic)
                enabled = provider is None or provider.enabled
                if builtin.transport == "frame":
                    plan.frame_topics.add(builtin.topic)
                    if not native:
                        plan.frames[alias] = builtin
                else:
                    plan.feeds[alias] = (topic, allowed)
            active = selected and selected.running
            if active:
                plan.readers.add(selected.key)
                topic = export_topic(selected.key, cap)
                # Keep the built-in subscription alive for merging or immediate fallback.
                if builtin and allowed and builtin.transport != "frame":
                    plan.feeds["/" + alias] = plan.feeds[alias]
                plan.feeds[alias] = (topic, True)
            elif not builtin or ambiguous:
                plan.feeds[alias] = (None, False)
            state = "ready"
            if not active:
                if selected:
                    state = "offline"
                elif not builtin or ambiguous:
                    state = "unbound" if candidates else "missing"
                elif not allowed:
                    state = "restricted"
                elif not enabled:
                    state = "disabled"
            plan.dependencies.append({
                "id": cap, "title": contract.title if contract else candidates[0].label if candidates else name,
                "plugin": owner, "provider": selected.plugin if selected else system_owner if allowed else None,
                "inherits": native and path.stem + ":" + cap not in self.choices,
                "required": cap in page.get("requires", []), "state": state, "page": path.stem,
                "selected": self.choices.get(path.stem + ":" + cap, ""), "source": selected.id if selected else "builtin" if builtin and allowed else None,
                "candidates": [s.id for s in candidates],
            })
        return plan

    def describe(self):
        pages, sources = self.snapshot
        dependencies = {}
        for path in pages:
            plan = self.resolve(library.Widget(path))
            if plan.dependencies:
                dependencies[path.stem] = plan.dependencies
        result = []
        keys = self.engine.providers.owners.keys() | sources.keys() | {d["id"] for deps in dependencies.values() for d in deps}
        for key in sorted(keys):
            contract = contracts.BUILTINS.get(key)
            providers = []
            topic = contract.topic if contract else None
            control = self.engine.capabilities.get(topic) if contract else None
            system_owner = self.engine.providers.owners.get(key)
            if key in self.engine.providers.owners:
                providers.append({"id": "builtin", "name": contract.title, "plugin": system_owner,
                                  "enabled": control.enabled if control else True, "fields": contract.fields.split(), "signals": contract.signals.split()})
            providers.extend({"id": s.id, "name": s.title, "plugin": s.plugin, "enabled": s.running,
                              "fields": list(s.fields), "signals": list(s.fields)} for s in sources.get(key, ()))
            consumers = [d for deps in dependencies.values() for d in deps if d["id"] == key]
            title = contract.title if contract else consumers[0]["title"] if consumers else sources[key][0].label
            result.append({"id": key, "title": title,
                           "alias": key.partition("@")[0], "topic": topic, "providers": providers,
                           "transport": contract.transport if contract else "worker",
                           "host_only": bool(contract and contract.host_only),
                           "strategy": contract.strategy if contract else "single",
                           "replaceable": bool(system_owner and contract.replaceable),
                           "configurable": bool(control), "consumers": consumers,
                           "selected": self.choices.get("builtin:" + key, "")})
        return result, dependencies
