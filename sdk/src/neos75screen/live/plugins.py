"""Versioned page bundles. Only declared files are copied. There is no script loader."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

from . import contracts, library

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


def _parse(raw, manifest=MANIFEST):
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
        if "runtime" in service:
            if service["runtime"] != "python" or not _filename(service.get("entry")).endswith(".py"):
                raise ValueError("托管服务需要 python 运行时和 .py 入口文件")
            entries[key]["runtime"] = "python"
        exports = contracts.ids(service, "provides")
        if exports:
            if "runtime" not in service:
                raise ValueError("只有托管服务可以公开能力")
            for cap in exports:
                if cap in contracts.BUILTINS and not contracts.BUILTINS[cap].replaceable:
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
            if contract and contract.host_only:
                raise ValueError(f"{contract.title}仅供内置页面使用")
        if len({v.partition("@")[0] for v in deps}) != len(deps):
            raise ValueError("同一页面不能重复引用同一能力或多个主版本")
        name = _filename(page.get("file"))
        if not re.fullmatch(re.escape(uid) + r"_[a-z0-9_-]+\.html", name):
            raise ValueError(f"页面请命名为 {uid}_页面标识.html，使用小写英文标识")
        names.append(name)
        if "service" in page:
            used.add(identifier(page["service"]))
    if sum("runtime" in s for s in entries.values()) > 8:
        raise ValueError("每个插件最多托管 8 项服务")
    if not used <= entries.keys() or any(not entries[k].get("provides") for k in entries.keys() - used):
        raise ValueError("页面引用的服务必须存在，独立服务需声明 provides")
    if any(n.lower() in (MANIFEST, LEGACY_MANIFEST) for n in names[1:]):
        raise ValueError("插件清单不能重复声明")
    if len(names) > 128 or len({n.lower() for n in names}) != len(names):
        raise ValueError("声明的文件重复或超过 128 个")
    return {"schema": 1, "id": uid, "name": _label(spec.get("name")), "version": _label(spec.get("version")),
            "pages": pages, "services": list(entries.values())}, names


@lru_cache(maxsize=128)
def _installed(folder, stamp):
    manifest = manifest_name(folder)
    return {**_parse(_read(folder, manifest, 65536), manifest)[0], "manifest": manifest}


def installed():
    result = []
    for folder in sorted(root().glob("[a-z]*")):
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            manifest = manifest_name(folder)
            stat = (folder / manifest).stat()
            spec = _installed(folder, (manifest, stat.st_mtime_ns, stat.st_size))
            if spec["id"] == folder.name:
                result.append(spec)
        except (ValueError, OSError):
            continue
    return result


def pages():
    for spec in installed():
        for page in spec["pages"]:
            path = root() / spec["id"] / page["file"]
            if path.is_file() and not path.is_symlink():
                yield path


def binding(path):
    if path.parent.parent.name != "plugins" or path.parent.parent != root().resolve():
        return None
    for spec in installed():
        if spec["id"] == path.parent.name:
            for page in spec["pages"]:
                if page["file"] == path.name and "service" in page:
                    return next(s for s in spec["services"] if s["id"] == page["service"])
    return None


def bundle(folder):
    """Read the exact bytes that will be installed or run."""
    if folder.is_symlink():
        raise ValueError("请选择插件实际目录")
    manifest = manifest_name(folder)
    raw = _read(folder, manifest, 65536)
    spec, names = _parse(raw, manifest)
    digest = hashlib.sha256()
    data = {manifest: raw}
    remaining = MAX_BYTES - len(raw)
    for name in names:
        if name != manifest:
            data[name] = _read(folder, name, remaining)
            remaining -= len(data[name])
        digest.update(hashlib.sha256(data[name]).digest())
    for page in spec["pages"]:
        markup = library._PageMarkup()
        markup.feed(data[page["file"]].decode("utf-8-sig", errors="replace"))
        linked = "companion" in re.split(r"[\s,]+", (markup.body or {}).get("data-feeds", "").lower())
        if linked != ("service" in page):
            raise ValueError(f"{page['file']} 的 data-feeds 和清单中的服务声明不一致")
    for service in spec["services"]:
        if service.get("runtime"):
            name = service["entry"]
            try:
                tree = ast.parse(data[name], filename=name)
            except SyntaxError as exc:
                raise ValueError(f"{name} 第 {exc.lineno} 行语法错误：{exc.msg}") from exc
            if not any(isinstance(x, ast.FunctionDef) and x.name == "apply" for x in tree.body):
                raise ValueError(f"{name} 需要定义 apply(ctx)")
    return spec, data, digest.hexdigest()


def review(uid):
    folder = root() / identifier(uid)
    spec, data, digest = bundle(folder)
    if spec["id"] != uid:
        raise ValueError("插件标识与安装目录不匹配")
    return {**spec, "digest": digest}, data


def inspect(folder, dirs=(), *, expected=None):
    from .feeds import is_builtin_page

    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError("请选择包含 plugin.json 的插件目录")
    with LOCK:
        spec, data, digest = bundle(folder)
        dest = root() / spec["id"]
        if dest.exists() or dest.is_symlink():
            raise ValueError("此插件已安装，请先移除旧版")
        taken = {n.lower() for n in library.widgets(dirs)}
        for item in spec["pages"]:
            page = folder / item["file"]
            if page.stem.lower() in taken or is_builtin_page(page):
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
        spec = next((p for p in installed() if p["id"] == identifier(uid)), None)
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
