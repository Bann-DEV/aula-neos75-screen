"""Supervise approved plugin snapshots independently of page rendering and HID ownership."""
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

from ..live import contracts, feeds, plugins
from ..live._provider_util import read_json_file, write_json_atomic
from ..processes import close_job, end_with_parent

WORKER = Path(__file__).with_name("plugin_worker.py")
STAGES = {10: "加载入口失败", 11: "初始化失败", 12: "页面回调出错", 13: "数据同步失败"}
TIMEOUT = 12


@dataclass
class Child:
    key: str
    name: str
    entry: str
    proc: subprocess.Popen
    exports: tuple = ()
    job: int | None = None


@dataclass
class Run:
    files: tempfile.TemporaryDirectory
    children: list[Child] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)
    ready: bool = False


class PluginHost:
    def __init__(self, engine, port):
        self.engine = engine
        self.port = port
        self.links = engine.companions
        self.path = engine.state_dir / "plugin-grants.json"
        self.runs: dict[str, Run] = {}
        self.errors: dict[str, str] = {}
        self.diagnostics: dict[str, dict] = {}
        self.history = {}
        self.closed = threading.Event()
        saved = read_json_file(self.path)
        self.grants = {k: v for k, v in saved.items() if isinstance(v, dict)} if isinstance(saved, dict) else {}

    def refresh_routes(self):
        self.engine.providers.sync()
        active = {child.key: child.exports for run in self.runs.values() if run.ready for child in run.children}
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

    def _system_contracts(self, uid):
        return [contracts.BUILTINS[cap] for cap, owner in self.engine.providers.owners.items() if owner == uid]

    def status(self, uid):
        with plugins.LOCK:
            system = self._system_contracts(uid)
            if system:
                enabled = any(not c.configurable or self.engine.capabilities.get(c.topic).enabled for c in system)
                return {"state": "enabled" if enabled else "stopped", "enabled": enabled,
                        "authorized": True, "error": None}
            run = self.runs.get(uid)
            error = self.errors.get(uid)
            state = "error" if error else ("running" if run.ready else "starting") if run else "stopped"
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
            from .automation import INPUTS
            return {"plugins": installed, "contracts": contracts, "inputs": INPUTS}

    def control(self, uid, action, ticket=None):
        with plugins.LOCK:
            if self.closed.is_set():
                raise ValueError("后台服务正在退出")
            plugins.identifier(uid)
            system = self._system_contracts(uid)
            if system:
                controls = [c for c in system if c.configurable]
                if not controls or action not in ("start", "stop", "restart"):
                    raise ValueError("此服务由宿主按需管理")
                for c in controls:
                    if action == "restart":
                        self.engine.update_capability(c.topic, {"enabled": False})
                    self.engine.update_capability(c.topic, {"enabled": action != "stop"})
                self._record(uid, action)
                return self.status(uid)
            if action in ("stop", "revoke"):
                self._record(uid, action)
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
            self.errors.pop(uid, None)
            self.diagnostics.pop(uid, None)
            try:
                self._record(uid, action)
                self._launch(uid, services, data, Path(spec["folder"]))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._fail(uid, str(exc) if isinstance(exc, ValueError) else "启动失败，请检查运行环境")
            self.refresh_routes()
            return self.status(uid)

    def _launch(self, uid, services, data, installed):
        run = self.runs[uid] = Run(tempfile.TemporaryDirectory(prefix="neos75-plugin-"))
        folder = Path(run.files.name)
        # The installed directory may have been edited since approval. Execute only the
        # verified bytes, without undeclared modules, Python path or desktop credentials.
        for name, content in data.items():
            (folder / name).write_bytes(content)
        allowed = {"HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "WINDIR",
                   "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        for svc in services:
            key = feeds.service_id(installed, svc["id"])
            proc = subprocess.Popen([sys.executable, "-I", "-B", "-u", str(WORKER)],
                                    cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            child = Child(key, svc["name"], svc["entry"], proc, tuple(svc.get("provides", ())))
            run.children.append(child)
            child.job = end_with_parent(proc)
            if os.name == "nt" and not child.job:
                raise ValueError("无法初始化插件进程管理")
            token = self.links.attach(key, svc["name"], child.exports)
            config = {"entry": svc["entry"], "port": self.port, "token": token}
            proc.stdin.write(json.dumps(config).encode() + b"\n")
            proc.stdin.flush()

    def _stop(self, uid, deadline=None):
        run = self.runs.pop(uid, None)
        if not run:
            return
        for child in run.children:
            with contextlib.suppress(OSError):
                child.proc.stdin.close()
        if deadline is None:
            deadline = time.monotonic() + .7
        for child in run.children:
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
            self.links.detach(child.key)
        with contextlib.suppress(OSError):
            run.files.cleanup()

    def _fail(self, uid, reason):
        self._stop(uid)
        self.errors[uid] = reason
        self._record(uid, "error")
        if uid in self.grants:
            self._save(uid, {**self.grants[uid], "enabled": False})
        self.refresh_routes()

    def _diagnose(self, uid, run, child):
        path = Path(run.files.name) / (".error-" + child.entry)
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

    def _check(self):
        with plugins.LOCK:
            for uid, run in list(self.runs.items()):
                for child in run.children:
                    code = child.proc.poll()
                    if code is not None:
                        if code in STAGES:
                            self._diagnose(uid, run, child)
                        self._fail(uid, child.name + " · " + STAGES.get(code, f"进程退出 ({code})"))
                        break
                    if not self.links.online(child.key):
                        if run.ready or time.monotonic() - run.started > TIMEOUT:
                            self._fail(uid, child.name + " · 服务未响应")
                        break
                else:
                    if not run.ready:
                        run.ready = True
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
        while not self.closed.wait(.5):
            try:
                self._check()
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self.engine.log(f"插件回收失败：{exc}")

    def close(self):
        self.closed.set()
        with plugins.LOCK:
            deadline = time.monotonic() + 1
            for run in self.runs.values():
                for child in run.children:
                    with contextlib.suppress(OSError):
                        child.proc.stdin.close()
            for uid in list(self.runs):
                self._stop(uid, deadline)
