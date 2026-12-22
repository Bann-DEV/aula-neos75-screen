"""Load reviewed host extensions from verified package snapshots, independent of installation root."""
from __future__ import annotations

import sys
import types
from functools import lru_cache

from ..live import contracts, distribution, plugins
from ..live.state_provider import StateStoreProvider


class ProviderContext:
    def __init__(self, engine, topic):
        self.engine = engine
        self.topic = topic
        self.status_link = engine._on_timer_status_link

    def changed(self, payload):
        self.engine.bus.publish(self.topic, payload)

    def create(self, factory, *, persistent=False, **options):
        root = self.engine.state_dir if persistent else self.engine.capabilities.cache_root
        return factory(self.engine.feeds, cache_root=root, log=self.engine.log, **options)


@lru_cache(maxsize=64)
def _entry(checksum, entry, source):
    # Only reached with bytes from the same verified snapshot. No package directory on sys.path,
    # no mutable pyc, no module name chosen by a plugin. Relative imports resolve against the SDK.
    package = contracts.__package__
    name = f"{package}._approved_{checksum}_{entry[:-3]}"
    module = types.ModuleType(name)
    module.__package__ = package
    module.__file__ = f"<{name}>"
    sys.modules[name] = module
    try:
        exec(compile(source, module.__file__, "exec", dont_inherit=True), module.__dict__)
        return module.apply
    except Exception:
        sys.modules.pop(name, None)
        raise


class ProviderRuntime:
    def __init__(self, engine):
        self.engine = engine
        # SDK capabilities are always available and have no owning package.
        self.owners = dict.fromkeys(contracts.SDK_CAPS)
        engine.capabilities.register(StateStoreProvider(
            engine.feeds, cache_root=engine.state_dir, log=engine.log, cycle_scoped=True))
        self.errors = {}
        self.sync()

    def sync(self):
        packages = {pkg["id"]: pkg for pkg in plugins.discover() if pkg["verified"]}
        for cap, uid in list(self.owners.items()):
            if uid is not None and uid not in packages:
                self.engine.capabilities.unregister(contracts.BUILTINS[cap].topic)
                del self.owners[cap]
        self.errors.clear()
        for uid, package in packages.items():
            snapshot = None
            for service in package["services"]:
                if service.get("runtime") not in ("host", "provider"):
                    continue
                cap, = service["provides"]
                if cap in self.owners:
                    continue
                try:
                    if snapshot is None:
                        spec, files = plugins.review(uid)
                        if spec["digest"] != distribution.index().get(uid):
                            raise ValueError("系统服务未通过完整性检查")
                        snapshot = spec, files
                    self._attach(*snapshot, cap, service["id"])
                    self.owners[cap] = uid
                except Exception as exc:
                    self.errors[uid] = "无法加载服务，请核对插件版本和文件"
                    self.engine.log(f"plugin {uid} ({cap}) init failed: {exc!r}")
                    if snapshot is None:
                        break

    def _attach(self, spec, files, cap, key):
        service = next(s for s in spec["services"] if s["id"] == key and s["provides"] == [cap])
        if service["runtime"] == "host":
            return
        entry = service["entry"]
        topic = contracts.BUILTINS[cap].topic
        apply = _entry(spec["digest"], entry, files[entry])
        provider = apply(ProviderContext(self.engine, topic))
        if provider.name != topic:
            provider.close()
            raise ValueError("服务与声明的能力不符")
        self.engine.capabilities.register(provider)
