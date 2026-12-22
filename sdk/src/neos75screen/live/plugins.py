"""One package format and discovery path for installed and bundled contributions."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

from . import contracts, distribution, library

MANIFEST = "plugin.json"
LEGACY_MANIFEST = "neos75.json"


def manifest_name(folder):
    if (folder / LEGACY_MANIFEST).exists():
        if (folder / MANIFEST).exists():
            raise ValueError("请只保留一个插件清单")
        return LEGACY_MANIFEST
    return MANIFEST


MAX_BYTES = 32 * 1024 * 1024
LOCK = threading.RLock()


def root() -> Path:
    return library.default_config().parent / "plugins"


_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value):
        raise ValueError("插件或服务标识应以小写字母开头，只含小写字母、数字、下划线或短横线")
    if _RESERVED.match(value):
        raise ValueError("请避开系统保留名称")
    return value


def _filename(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}", value)
            or value.endswith(".") or _RESERVED.match(value)):
        raise ValueError("插件文件必须位于同一目录，文件名仅支持英文字母、数字、点、下划线和短横线")
    return value


def _label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or not value.isprintable():
        raise ValueError("插件、版本和服务需要简短的名称")
    return value.strip()


def _read(folder, name, limit):
    path = folder / name
    if path.is_symlink() or not path.is_file() or path.resolve().parent != folder.resolve():
        raise ValueError(f"文件缺失或为链接：{name}")
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("插件包过大，清单上限 64 KiB，文件总计上限 32 MiB")
    return data


def _parse(raw, manifest=MANIFEST, *, trusted=False):
    try:
        spec = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("无法解析插件清单") from exc
    if (not isinstance(spec, dict) or spec.get("schema") != 1 or isinstance(spec["schema"], bool)
            or set(spec) - {"schema", "id", "name", "version", "pages", "services", "files"}):
        raise ValueError("不支持此插件清单或字段，请使用 schema 1")
    uid = identifier(spec.get("id"))
    pages, services, files = spec.get("pages", []), spec.get("services", []), spec.get("files", [])
    if not all(isinstance(x, list) for x in (pages, services, files)) or len(pages) > 32 or not (pages or services):
        raise ValueError("至少提供一张页面或一项服务，页面最多 32 张")
    entries = {}
    names = [manifest, *map(_filename, files)]
    for service in services:
        if not isinstance(service, dict) or set(service) - {"id", "name", "entry", "runtime", "provides", "fields"}:
            raise ValueError("服务声明无效")
        key = identifier(service.get("id"))
        if key in entries:
            raise ValueError("服务标识重复")
        entries[key] = {"id": key, "name": _label(service.get("name"))}
        exports = contracts.ids(service, "provides")
        runtime = service.get("runtime")
        if runtime in ("provider", "host"):
            if not trusted:
                raise ValueError("系统服务需要与应用内置的审核记录完全一致")
            contract = contracts.BUILTINS.get(exports[0]) if len(exports) == 1 else None
            if not contract or (runtime == "provider") != contract.configurable:
                raise ValueError("系统服务声明不匹配")
            if runtime == "host" and "entry" in service:
                raise ValueError("宿主通道不执行插件代码")
        elif "runtime" in service and runtime != "python":
            raise ValueError("未知的插件运行时")
        if runtime:
            if runtime != "host" and not _filename(service.get("entry")).endswith(".py"):
                raise ValueError("托管服务需要 .py 入口文件")
            entries[key]["runtime"] = runtime
        if exports:
            if "runtime" not in service:
                raise ValueError("只有托管服务可以公开能力")
            for cap in exports:
                if runtime == "python" and cap in contracts.BUILTINS and not contracts.BUILTINS[cap].replaceable:
                    raise ValueError("此能力仅由内置服务提供")
            entries[key]["provides"] = exports
        if "fields" in service:
            fields = service["fields"]
            if not isinstance(fields, dict) or not fields.keys() <= set(exports):
                raise ValueError("fields 应按提供的能力声明")
            for values in fields.values():
                if not isinstance(values, list) or len(values) > 64:
                    raise ValueError("fields 应为字段名数组")
                for value in values:
                    _label(value)
            entries[key]["fields"] = fields
        if "entry" in service:
            entries[key]["entry"] = _filename(service["entry"])
            names.append(service["entry"])
    used = set()
    for page in pages:
        if not isinstance(page, dict) or set(page) - {"file", "service", "requires", "optional"}:
            raise ValueError("页面声明无效")
        deps = contracts.ids(page, "requires") + contracts.ids(page, "optional")
        for cap in deps:
            contract = contracts.BUILTINS.get(cap)
            if contract and contract.host_only and not trusted:
                raise ValueError(f"{contract.title}仅供内置页面使用")
        if len({v.partition("@")[0] for v in deps}) != len(deps):
            raise ValueError("同一页面不能重复引用同一能力或多个主版本")
        name = _filename(page.get("file"))
        if not re.fullmatch(r"[a-z][a-z0-9_-]*\.html", name) or name == "builtin.html":
            raise ValueError("页面需使用小写英文标识和 .html 扩展名")
        names.append(name)
        if "service" in page:
            used.add(identifier(page["service"]))
    if sum(s.get("runtime") == "python" for s in entries.values()) > 8:
        raise ValueError("每个插件最多托管 8 项服务")
    if not used <= entries.keys() or any(not entries[k].get("provides") for k in entries.keys() - used):
        raise ValueError("页面引用的服务必须存在，独立服务需声明 provides")
    if any(n.lower() in (MANIFEST, LEGACY_MANIFEST) for n in names[1:]):
        raise ValueError("插件清单不能重复声明")
    if len(names) > 128 or len({n.lower() for n in names}) != len(names):
        raise ValueError("声明的文件重复或超过 128 个")
    return {"schema": 1, "id": uid, "name": _label(spec.get("name")), "version": _label(spec.get("version")),
            "pages": pages, "services": list(entries.values())}, names


def digest(data, names):
    checksum = hashlib.sha256()
    for name in names:
        checksum.update(hashlib.sha256(data[name]).digest())
    return checksum.hexdigest()


def bundle(folder):
    """Privileges follow verified bytes, never an ID, filename or installation directory."""
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("请选择插件实际目录")
    manifest = manifest_name(folder)
    raw = _read(folder, manifest, 65536)
    spec, names = _parse(raw, manifest, trusted=True)
    data = {manifest: raw}
    remaining = MAX_BYTES - len(raw)
    for name in names[1:]:
        data[name] = _read(folder, name, remaining)
        remaining -= len(data[name])
    checksum = digest(data, names)
    if distribution.index().get(spec["id"]) != checksum:
        _parse(raw, manifest)
    for page in spec["pages"]:
        markup = library._PageMarkup()
        markup.feed(data[page["file"]].decode("utf-8-sig", errors="replace"))
        linked = "companion" in re.split(r"[\s,]+", (markup.body or {}).get("data-feeds", "").lower())
        if linked != ("service" in page):
            raise ValueError(f"{page['file']} 的 data-feeds 和清单中的服务声明不一致")
    for service in spec["services"]:
        if service.get("runtime") in ("python", "provider"):
            name = service["entry"]
            try:
                tree = ast.parse(data[name], filename=name)
            except SyntaxError as exc:
                raise ValueError(f"{name} 第 {exc.lineno} 行语法错误：{exc.msg}") from exc
            if not any(isinstance(x, ast.FunctionDef) and x.name == "apply" for x in tree.body):
                raise ValueError(f"{name} 需要定义 apply(ctx)")
    return spec, data, checksum


@lru_cache(maxsize=256)
def _installed(folder, manifest, stamp):
    spec, files, checksum = bundle(folder)
    return ({**spec, "manifest": manifest, "folder": str(folder),
             "verified": distribution.index().get(spec["id"]) == checksum}, tuple(files))


def package(folder):
    if folder.is_symlink() or not folder.is_dir():
        return None
    try:
        manifest = manifest_name(folder)
        stamp = _stamp(folder / manifest)
        spec, files = _installed(folder, manifest, stamp)
        if spec["verified"] and folder.parent != distribution.bundled_root():
            # A user can edit the installed copy without touching its manifest. Invalidate
            # page privileges on any asset change. Host execution always re-reads actual bytes.
            changes = tuple(_stamp(folder / name) for name in files)
            spec, _ = _installed(folder, manifest, changes)
        if spec["id"] == folder.name:
            return spec
    except (ValueError, OSError):
        pass
    return None


def _stamp(path):
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns


def installed():
    return [pkg for folder in sorted(root().glob("[a-z]*")) if (pkg := package(folder))]


@lru_cache(maxsize=8)
def _preinstalled(bundled, stamp):
    # The application tree is immutable for the life of the process. Workers are still reviewed
    # from disk before every launch and never execute a cached folder.
    # Source builds share an output directory across revisions. A renamed package
    # can leave an old copy that would otherwise shadow the current page.
    if distribution.is_source_tree(library.ROOT):
        folders = (bundled / uid for uid in sorted(distribution.index()))
    else:
        folders = sorted(bundled.glob("[a-z]*"))
    return {folder.name: pkg for folder in folders if (pkg := package(folder))}


def discover():
    """Both installation roots use the same parser. A bundled ID cannot be shadowed."""
    bundled = distribution.bundled_root()
    shipped = _preinstalled(bundled, library._dir_mtime(bundled))
    for pkg in installed():
        if pkg["id"] not in shipped:
            yield {**pkg, "bundled": False}
    for pkg in shipped.values():
        yield {**pkg, "bundled": True}


def pages():
    for spec in discover():
        for page in spec["pages"]:
            path = Path(spec["folder"]) / page["file"]
            if path.is_file() and not path.is_symlink():
                yield path


@lru_cache(maxsize=32)
def _canonical(folder):
    return folder.resolve()


def page_package(path):
    bundled = distribution.bundled_root()
    if path.parent.parent == _canonical(bundled):
        pkg = _preinstalled(bundled, library._dir_mtime(bundled)).get(path.parent.name)
    elif path.parent.parent == _canonical(root()):
        pkg = package(path.parent)
    else:
        return None
    if pkg and any(page["file"] == path.name for page in pkg["pages"]):
        return pkg
    return None


def binding(path):
    spec = page_package(path)
    if spec:
        for page in spec["pages"]:
            if page["file"] == path.name and "service" in page:
                return next(s for s in spec["services"] if s["id"] == page["service"])
    return None


def review(uid):
    uid = identifier(uid)
    folder = distribution.bundled_root() / uid
    if not folder.is_dir():
        folder = root() / uid
    spec, data, digest = bundle(folder)
    if spec["id"] != uid:
        raise ValueError("插件标识与安装目录不匹配")
    return {**spec, "folder": str(folder), "digest": digest}, data


def inspect(folder, dirs=(), *, expected=None):
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError("请选择包含 plugin.json 的插件目录")
    with LOCK:
        spec, data, digest = bundle(folder)
        dest = root() / spec["id"]
        if dest.exists() or dest.is_symlink() or (distribution.bundled_root() / spec["id"]).exists():
            raise ValueError("此插件已安装，请先移除旧版")
        taken = {n.lower() for n in library.widgets(dirs)}
        for item in spec["pages"]:
            page = folder / item["file"]
            if page.stem.lower() in taken:
                raise ValueError(f"页面名已被使用：{page.stem}")
        if expected is None:
            return {**spec, "digest": digest}
        if expected != digest:
            raise ValueError("插件内容已改变，请重新确认")
        root().mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=root()) as tmp:
            staging = Path(tmp) / spec["id"]
            staging.mkdir()
            for name, content in data.items():
                (staging / name).write_bytes(content)
            staging.rename(dest)
        return spec


def remove(uid, engine, *, before_remove=None):
    from .feeds import companion_id

    with LOCK:
        if (distribution.bundled_root() / identifier(uid)).is_dir():
            raise ValueError("随应用安装的插件不能移除")
        spec = next((p for p in installed() if p["id"] == uid), None)
        if not spec:
            raise ValueError("插件未安装")
        folder = root() / uid
        files = [folder / p["file"] for p in spec["pages"]]
        selected = {entry.partition("?")[0] for entry in engine.pages()}
        if any(p.stem in selected or str(p.resolve()) in selected for p in files):
            raise ValueError("请先将插件页面从旋钮循环中移除")
        if before_remove:
            before_remove(uid)
        for key in {companion_id(p.resolve()) for p in files}:
            engine.companions.revoke(key)
        with tempfile.TemporaryDirectory(prefix=".remove-", dir=root()) as tmp:
            folder.rename(Path(tmp) / uid)
        return {"ok": True}


def scaffold(folder, template=None):
    """Compose independent starters. The manifest has no plugin kind."""
    parts = {template} if isinstance(template, str) else set(template or ())
    if not parts or "bundle" in parts:
        parts.discard("bundle")
        parts.update(("page", "provider"))
    if parts - {"page", "provider"}:
        raise ValueError("未知的插件模板")
    uid = identifier(folder.name)
    cap = "clock.local@1"
    manifest = {"schema": 1, "id": uid, "name": uid, "version": "1.0.0", "pages": [], "services": []}
    files = {}
    if "provider" in parts:
        manifest["services"].append({"id": "clock", "name": "本机时间", "runtime": "python", "entry": "clock.py",
                                     "provides": [cap], "fields": {cap: ["time"]}})
        files["clock.py"] = '''from datetime import datetime


def apply(ctx):
    def tick():
        ctx.publish({"time": datetime.now().strftime("%H:%M:%S")})

    ctx.every(1, tick)
'''
    if "page" in parts:
        filename = uid + "_main.html"
        manifest["pages"].append({"file": filename, "requires": [cap]})
        files[filename] = '''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="screen:title" content="本机时间">
<style>
body { margin:0; width:480px; height:360px; display:grid; place-items:center;
       background:#15171b; color:#f5f5f5; font:600 72px monospace; }
</style></head>
<body data-status="off" data-fps="1">
<time>--:--:--</time>
<script>
window.screenUpdate = frame => {
  if (frame.feeds_reset || Object.hasOwn(frame.feeds || {}, "clock.local")) {
    document.querySelector("time").textContent = frame.feeds?.["clock.local"]?.value?.time || "--:--:--";
  }
};
</script></body></html>
'''
    files[MANIFEST] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    folder.mkdir(parents=True, exist_ok=False)
    for name, content in files.items():
        (folder / name).write_text(content, encoding="utf-8")
