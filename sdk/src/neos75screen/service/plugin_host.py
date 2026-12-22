"""Run approved plugin services only while a page or active rule needs them."""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..live import contracts, distribution, feeds, library, plugins
from ..live._provider_util import read_json_file, write_json_atomic
from ..processes import close_job, end_with_parent

WORKER = Path(__file__).with_name("plugin_worker.py")
STAGES = {10: "加载入口失败", 11: "初始化失败", 12: "页面回调出错", 13: "数据同步失败"}
TIMEOUT = 12

# Pre-consolidation API IDs targeted a single capability. Never expand a
# legacy start/stop request to other services in the same distribution.
LEGACY_TOPICS = {
    "screen-player": "media", "screen-artwork": "artwork", "screen-spectrum": "spectrum",
    "screen-lyrics": "lyrics", "screen-media-history": "media_history", "screen-timer": "timer",
    "screen-keymap": "keymap", "screen-typing": "typing", "screen-traffic": "traffic",
    "screen-agent": "agent", "screen-status": "status", "screen-custom-data": "custom",
    "screen-state": "state",
}


def _worker_environment(uid, data):
    allowed = {"HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "WINDIR",
               "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    # Only the authorized, byte-identical shipped example may inherit its own credentials.
    credentials = {"ci-status": ("NEOS75_GITHUB_TOKEN",),
                   "home-assistant": ("NEOS75_HA_TOKEN", "NEOS75_HA_URL")}
    if uid in credentials:
        with contextlib.suppress(OSError, ValueError):
            _, shipped, _ = plugins.bundle(library.ROOT / "examples" / uid.replace("-", "_"))
            if data == shipped:
                allowed.update(credentials[uid])
    return {k: v for k, v in os.environ.items() if k.upper() in allowed}


@dataclass
class Child:
    key: str
    name: str
    entry: str
    proc: subprocess.Popen
    files: tempfile.TemporaryDirectory
    exports: tuple = ()
    job: int | None = None
    started: float = field(default_factory=time.monotonic)
    ready: bool = False


@dataclass
class Run:
    children: list[Child] = field(default_factory=list)

    @property
    def ready(self):
        return all(child.ready for child in self.children)


class PluginHost:
    def __init__(self, engine, port):
        self.engine = engine
        self.port = port
        self.links = engine.companions
        self.path = engine.state_dir / "plugin-grants.json"
        self.runs: dict[str, Run] = {}
        self.service_keys: dict[str, set[str]] = {}
        self.errors: dict[str, str] = {}
        self.diagnostics: dict[str, dict] = {}
        self.history = {}
        self.closed = threading.Event()
        saved = read_json_file(self.path)
        self.grants = {k: v for k, v in saved.items() if isinstance(v, dict)} if isinstance(saved, dict) else {}

    def refresh_routes(self):
        self.engine.providers.sync()
        active = {child.key: child.exports for run in self.runs.values() for child in run.children if child.ready}
        self.engine.registry.refresh(active)
        self.engine.routes_changed()

    def _record(self, uid, event):
        rows = self.history.setdefault(uid, [])
        rows.append({"at": time.time(), "event": event, **self.diagnostics.get(uid, {})})
        del rows[:-50]

    def remove(self, uid):
        with plugins.LOCK:
            def revoke(key):
                if key in self.grants or key in self.runs:
                    self.control(key, "revoke")
                self.engine.registry.forget(key)
            result = plugins.remove(uid, self.engine, before_remove=revoke)
            self.history.pop(uid, None)
            self.refresh_routes()
            return result

    def _save(self, uid, grant):
        grants = dict(self.grants)
        if grant is None:
            grants.pop(uid, None)
        else:
            grants[uid] = grant
        if not write_json_atomic(self.path, grants):
            raise ValueError("无法保存插件授权")
        self.grants = grants

    def _approve(self, spec, ticket):
        # A management API token alone cannot approve a new executable. Electron's main
        # process creates this one-use receipt after the native confirmation dialog.
        if not isinstance(ticket, str) or not re.fullmatch("[a-f0-9]{48}", ticket):
            raise ValueError("请在桌面应用中确认运行授权")
        receipt = self.path.parent / (".consent-" + ticket)
        grant = read_json_file(receipt)
        receipt.unlink(missing_ok=True)
        if (not isinstance(grant, dict) or grant.get("digest") != spec["digest"]
                or grant.get("id") != spec["id"] or not isinstance(grant.get("at"), (int, float))
                or abs(time.time() - grant["at"]) > 120):
            raise ValueError("插件内容已变更或授权已过期，请重新确认")

    def legacy_contract(self, uid):
        topic = LEGACY_TOPICS.get(uid)
        if topic and not any(p["id"] == uid for p in plugins.discover()):
            contract = contracts.TOPICS[topic]
            if contract.id in self.engine.providers.owners:
                return contract
        return None

    def _system_contracts(self, uid):
        if legacy := self.legacy_contract(uid):
            return [legacy]
        return [contracts.BUILTINS[cap] for cap, owner in self.engine.providers.owners.items() if owner == uid]

    def lookup(self, uid):
        """Keep read-only logs and dependency queries working for former package IDs."""
        catalog = self.list()
        for pkg in catalog["plugins"]:
            if pkg["id"] == uid:
                return pkg
        if legacy := self.legacy_contract(uid):
            owner = self.engine.providers.owners[legacy.id]
            deps = next((p["dependencies"] for p in catalog["plugins"] if p["id"] == owner), [])
            consumers = next(c["consumers"] for c in catalog["contracts"] if c["id"] == legacy.id)
            return {"id": uid, "host": self.status(uid), "dependencies": deps,
                    "consumers": sorted({d["page"] for d in consumers if d["source"] == "builtin"})}
        if uid.startswith("screen-") and (paths := distribution.collections(library.ROOT).get(uid[7:])):
            names = {path.stem for path in paths}
            deps = [d for c in catalog["contracts"] for d in c["consumers"] if not d["plugin"] and d["page"] in names]
            return {"id": uid, "host": self.status(uid), "dependencies": deps, "consumers": []}
        return None

    def status(self, uid):
        with plugins.LOCK:
            system = self._system_contracts(uid)
            if system:
                states = {c.topic: not c.configurable or self.engine.capabilities.get(c.topic).enabled for c in system}
                enabled = any(states.values())
                return {"state": "enabled" if enabled else "stopped", "enabled": enabled,
                        "authorized": True, "error": None, "capabilities": states}
            run = self.runs.get(uid)
            error = self.errors.get(uid)
            state = "error" if error else ("running" if run.ready else "starting") if run else "stopped"
            if state == "stopped" and uid in self.service_keys:
                state = "idle"
            result = {"state": state, "authorized": uid in self.grants, "error": error,
                      "enabled": bool(self.grants.get(uid, {}).get("enabled"))}
            if uid in self.diagnostics:
                result["diagnostic"] = self.diagnostics[uid]
            return result

    def list(self):
        with plugins.LOCK:
            contracts, deps = self.engine.registry.describe()
            needs, consumers = {}, {}
            for dependencies in deps.values():
                for dep in dependencies:
                    if dep["plugin"]:
                        needs.setdefault(dep["plugin"], []).append(dep)
                    if dep["provider"]:
                        consumers.setdefault(dep["provider"], set()).add(dep["page"])
            installed = []
            for pkg in plugins.discover():
                uid = pkg["id"]
                host = self.status(uid)
                if error := self.engine.providers.errors.get(uid):
                    host.update(state="error", error=error)
                installed.append({**pkg, "host": host, "dependencies": needs.get(uid, []),
                                  "consumers": sorted(consumers.get(uid, ()))})
            for contract in contracts:
                for source in contract["providers"]:
                    if source["id"] != "builtin":
                        source["enabled"] = source["plugin"] in self.service_keys
            from .automation import INPUTS
            return {"plugins": installed, "contracts": contracts, "inputs": INPUTS}

    def control(self, uid, action, ticket=None):
        with plugins.LOCK:
            if self.closed.is_set():
                raise ValueError("后台服务正在退出")
            plugins.identifier(uid)
            system = self._system_contracts(uid)
            if system:
                if len(system) > 1:
                    raise ValueError("此插件包含多项能力，请分别设置需要的能力")
                c = system[0]
                if not c.configurable or action not in ("start", "stop", "restart"):
                    raise ValueError("此服务由宿主按需管理")
                if action == "restart":
                    self.engine.update_capability(c.topic, {"enabled": False})
                self.engine.update_capability(c.topic, {"enabled": action != "stop"})
                self._record(uid, action)
                return self.status(uid)
            if action in ("stop", "revoke"):
                self._record(uid, action)
                self.service_keys.pop(uid, None)
                self._stop(uid)
                if uid in self.grants:
                    self._save(uid, None if action == "revoke" else {**self.grants[uid], "enabled": False})
                self.errors.pop(uid, None)
                self.diagnostics.pop(uid, None)
                self.refresh_routes()
                return self.status(uid)
            if action not in ("start", "restart", "authorize"):
                raise ValueError("未知的插件操作")
            try:
                spec, data = plugins.review(uid)
            except (ValueError, OSError):
                if uid in self.grants:
                    self.control(uid, "revoke")
                raise
            services = [s for s in spec["services"] if s.get("runtime") == "python"]
            if not services:
                raise ValueError("没有需要托管的服务")
            if action == "authorize":
                self._approve(spec, ticket)
            elif self.grants.get(uid, {}).get("digest") != spec["digest"]:
                self.control(uid, "revoke")
                raise ValueError("尚未授权或文件已变更，请重新授权")
            if uid in self.runs and action == "start":
                return self.status(uid)
            self._save(uid, {"digest": spec["digest"], "enabled": True})
            self._stop(uid)
            installed = Path(spec["folder"])
            self.service_keys[uid] = {feeds.service_id(installed, s["id"]) for s in services}
            self.errors.pop(uid, None)
            self.diagnostics.pop(uid, None)
            try:
                self._record(uid, action)
                self._launch(uid, services, data, installed)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._fail(uid, str(exc) if isinstance(exc, ValueError) else "启动失败，请检查运行环境")
            self.refresh_routes()
            return self.status(uid)

    def _launch(self, uid, services, data, installed):
        run = self.runs.get(uid)
        wanted = self.links.demand() & self.service_keys[uid]
        if run:
            wanted.difference_update(child.key for child in run.children)
        if not wanted:
            return
        if not run:
            run = self.runs[uid] = Run()
        env = _worker_environment(uid, data)
        for svc in services:
            key = feeds.service_id(installed, svc["id"])
            if key not in wanted:
                continue
            # Another service may already be running in a writable directory. Each
            # new child must start from the freshly verified snapshot.
            with contextlib.ExitStack() as pending:
                files = tempfile.TemporaryDirectory(prefix="neos75-plugin-")
                pending.callback(files.cleanup)
                for name, content in data.items():
                    (Path(files.name) / name).write_bytes(content)
                proc = subprocess.Popen([sys.executable, "-I", "-B", "-u", str(WORKER)],
                                        cwd=files.name, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                pending.pop_all()
            child = Child(key, svc["name"], svc["entry"], proc, files, tuple(svc.get("provides", ())))
            run.children.append(child)
            child.job = end_with_parent(proc)
            if os.name == "nt" and not child.job:
                raise ValueError("无法初始化插件进程管理")
            token = self.links.attach(key, svc["name"], child.exports)
            config = {"entry": svc["entry"], "port": self.port, "token": token}
            proc.stdin.write(json.dumps(config).encode() + b"\n")
            proc.stdin.flush()

    def _stop(self, uid, deadline=None, *, keep=()):
        run = self.runs.get(uid)
        if not run:
            return
        retiring = [child for child in run.children if child.key not in keep]
        for child in retiring:
            with contextlib.suppress(OSError):
                child.proc.stdin.close()
            self.links.detach(child.key)
        if deadline is None:
            deadline = time.monotonic() + .7
        for child in retiring:
            proc = child.proc
            try:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            if child.job:
                close_job(child.job)
            elif os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
            run.children.remove(child)
            with contextlib.suppress(OSError):
                child.files.cleanup()
        if run.children:
            return
        del self.runs[uid]

    def _fail(self, uid, reason):
        self.service_keys.pop(uid, None)
        self._stop(uid)
        self.errors[uid] = reason
        self._record(uid, "error")
        if uid in self.grants:
            self._save(uid, {**self.grants[uid], "enabled": False})
        self.refresh_routes()

    def _diagnose(self, uid, child):
        path = Path(child.files.name) / (".error-" + child.entry)
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024:
                return
            info = read_json_file(path)
            if not isinstance(info, dict) or not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,79}", str(info.get("exception", ""))):
                return
            result = {"entry": child.entry, "exception": info["exception"]}
            if (re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}\.py", str(info.get("file", "")))
                    and type(info.get("line")) is int and 0 < info["line"] <= 10000000):
                result.update(file=info["file"], line=info["line"])
            self.diagnostics[uid] = result
        except (OSError, RecursionError):
            pass

    def _reconcile(self):
        """Stop unused children first. A change in demand never grants permission to run new code."""
        demand, keep = self.links.worker_changes()
        changed = False
        for uid, run in list(self.runs.items()):
            if any(child.key not in keep for child in run.children):
                self._stop(uid, keep=keep)
                self._record(uid, "idle" if uid not in self.runs else "release")
                changed = True
        for uid, keys in list(self.service_keys.items()):
            run = self.runs.get(uid)
            active = {child.key for child in run.children} if run else set()
            if not (keys & demand) - active:
                continue
            try:
                spec, data = plugins.review(uid)
                if self.grants[uid]["digest"] != spec["digest"]:
                    raise ValueError("插件内容已变更，请重新授权")
                self._launch(uid, spec["services"], data, Path(spec["folder"]))
                changed = True
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._fail(uid, str(exc) if isinstance(exc, ValueError) else "启动失败，请检查运行环境")
        if changed:
            self.refresh_routes()

    def _check(self):
        with plugins.LOCK:
            if self.closed.is_set():
                return
            if self.links.demand_changed.is_set():
                self._reconcile()
            for uid, run in list(self.runs.items()):
                was_ready = run.ready
                for child in run.children:
                    code = child.proc.poll()
                    if code is not None:
                        if code in STAGES:
                            self._diagnose(uid, child)
                        self._fail(uid, child.name + " · " + STAGES.get(code, f"进程退出 ({code})"))
                        break
                    if not self.links.online(child.key):
                        if child.ready or time.monotonic() - child.started > TIMEOUT:
                            self._fail(uid, child.name + " · 服务未响应")
                        break
                    child.ready = True
                else:
                    if not was_ready:
                        self._record(uid, "running")
                        self.refresh_routes()

    def monitor(self):
        with plugins.LOCK:
            for uid, grant in list(self.grants.items()):
                if grant.get("enabled") is True and not self.closed.is_set():
                    try:
                        self.control(uid, "start")
                    except (ValueError, OSError):
                        self.errors[uid] = "插件文件已改变，请检查并重新授权"
                        self.refresh_routes()
        while not self.closed.is_set():
            self.links.demand_changed.wait(.5)
            try:
                self._check()
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self.engine.log(f"插件回收失败：{exc}")
                self.closed.wait(.5)
                self.links.demand_changed.set()

    def close(self):
        self.closed.set()
        self.links.demand_changed.set()
        with plugins.LOCK:
            deadline = time.monotonic() + 1
            for run in self.runs.values():
                for child in run.children:
                    with contextlib.suppress(OSError):
                        child.proc.stdin.close()
            for uid in list(self.runs):
                self._stop(uid, deadline)
