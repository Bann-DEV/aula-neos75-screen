"""Resolve page requirements against immutable routing snapshots, outside the frame loop."""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import parse_qsl

from ..live import contracts, feeds, library, plugins
from ..live._provider_util import read_json_file, write_json_atomic
from .companions import export_topic


@dataclass
class Plan:
    feeds: dict = field(default_factory=dict)
    frames: dict = field(default_factory=dict)
    readers: set = field(default_factory=set)
    spectrum: bool = False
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
        pages, sources = {}, {}
        for package in plugins.installed():
            uid = package["id"]
            for page in package["pages"]:
                pages[plugins.root().resolve() / uid / page["file"]] = (uid, page)
            for service in package["services"]:
                key = feeds.service_id(plugins.root() / uid, service["id"])
                for cap in service.get("provides", ()):
                    fields = service.get("fields", {}).get(cap, ())
                    source = Source(uid + "/" + service["id"], package["name"] + " · " + service["name"],
                                    service["name"], uid, key, tuple(fields), cap in active.get(key, ()))
                    sources.setdefault(cap, []).append(source)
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
        if source == "builtin" and (cap not in contracts.BUILTINS or cap == "screen.pip@1"):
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
        owner, page = ("builtin", contracts.declarations(path)) if native else pages.get(path, ("", {}))
        selector = "builtin" if native else path.stem
        attrs = library.page_attributes(path)
        opts = dict(parse_qsl(widget.query, keep_blank_values=True))
        parsed = feeds.parse_feed_specs(raw or attrs.get("data-feeds"), opts)
        policy = self.engine.feed_policy
        for alias, topic in parsed.items():
            plan.feeds[alias] = (topic, policy.is_authorized(widget, topic))
        if feeds.has_companion(path):
            plan.feeds["companion"] = ("companion:" + feeds.companion_id(path), True)
        for cap in page.get("requires", []) + page.get("optional", []):
            builtin = contracts.BUILTINS.get(cap)
            if cap == "audio.spectrum@1":
                plan.spectrum = True
            name = cap.partition("@")[0]
            alias = builtin.topic if native and builtin else name
            chosen = self.choices.get(selector + ":" + cap, "")
            candidates = sources.get(cap, ())
            selected = next((s for s in candidates if s.id == chosen), None)
            if not chosen and not native:
                selected = next((s for s in candidates if s.plugin == owner), None)
            allowed = False
            if builtin:
                topic = parsed.get(builtin.topic, builtin.topic)
                if builtin.strategy == "instance" and builtin.topic not in parsed:
                    param = {"weather": "city", "state": "namespace"}.get(builtin.topic, "channel")
                    topic = feeds.resolve_subscription_spec(builtin.topic + ":{" + param + "}", opts)[1]
                allowed = native or builtin.transport == "frame" or policy.is_authorized(widget, topic)
                if chosen == "builtin" and builtin.id != "screen.pip@1":
                    allowed = True
                if not native and cap == "screen.pip@1":
                    allowed = False
                provider = self.engine.capabilities.get(builtin.topic)
                enabled = provider is None or provider.enabled
                if builtin.transport == "frame":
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
            elif not builtin:
                plan.feeds[alias] = (None, False)
            state = "ready"
            if not active:
                if selected:
                    state = "offline"
                elif not builtin:
                    state = "unbound" if candidates else "missing"
                elif not allowed:
                    state = "restricted"
                elif not enabled:
                    state = "disabled"
            plan.dependencies.append({
                "id": cap, "title": builtin.title if builtin else candidates[0].label if candidates else name,
                "required": cap in page.get("requires", []), "state": state, "page": path.stem,
                "selected": chosen, "source": selected.id if selected else "builtin" if builtin and allowed else None,
                "candidates": [s.id for s in candidates],
            })
        return plan

    def describe(self):
        pages, sources = self.snapshot
        builtins = [p for p in library.widgets().values() if feeds.is_builtin_page(p)]
        dependencies = {}
        for path in [*builtins, *pages]:
            plan = self.resolve(library.Widget(path))
            if plan.dependencies:
                dependencies[path.stem] = plan.dependencies
        result = []
        keys = set(contracts.BUILTINS) | sources.keys() | {d["id"] for deps in dependencies.values() for d in deps}
        for key in sorted(keys):
            contract = contracts.BUILTINS.get(key)
            providers = []
            topic = contract.topic if contract else None
            control = self.engine.capabilities.get(topic) if contract else None
            if contract:
                providers.append({"id": "builtin", "name": contract.title, "plugin": "builtin",
                                  "enabled": control.enabled if control else True, "fields": contract.fields.split()})
            providers.extend({"id": s.id, "name": s.title, "plugin": s.plugin, "enabled": s.running,
                              "fields": list(s.fields)} for s in sources.get(key, ()))
            consumers = [d for deps in dependencies.values() for d in deps if d["id"] == key]
            title = contract.title if contract else consumers[0]["title"] if consumers else sources[key][0].label
            result.append({"id": key, "title": title,
                           "alias": key.partition("@")[0], "topic": topic, "providers": providers,
                           "transport": contract.transport if contract else "worker",
                           "strategy": contract.strategy if contract else "single",
                           "replaceable": bool(contract and contract.replaceable),
                           "configurable": bool(control), "consumers": consumers,
                           "selected": self.choices.get("builtin:" + key, "")})
        return result, dependencies
