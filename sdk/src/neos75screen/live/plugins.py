"""Versioned page bundles. Only declared files are copied. There is no script loader."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

from . import library

MANIFEST = "neos75.json"
MAX_BYTES = 32 * 1024 * 1024
LOCK = threading.RLock()


def root() -> Path:
    return library.default_config().parent / "plugins"


_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)


def _identifier(value):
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


def _parse(raw):
    try:
        spec = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("无法解析 neos75.json") from exc
    if (not isinstance(spec, dict) or spec.get("schema") != 1 or isinstance(spec["schema"], bool)
            or set(spec) - {"schema", "id", "name", "version", "pages", "services", "files"}):
        raise ValueError("不支持此插件清单或字段，请使用 schema 1")
    uid = _identifier(spec.get("id"))
    pages, services, files = spec.get("pages"), spec.get("services", []), spec.get("files", [])
    if not all(isinstance(x, list) for x in (pages, services, files)) or not 1 <= len(pages) <= 32:
        raise ValueError("插件需声明 1 到 32 张页面")
    entries = {}
    names = [MANIFEST, *map(_filename, files)]
    for service in services:
        if not isinstance(service, dict) or set(service) - {"id", "name", "entry"}:
            raise ValueError("服务声明无效")
        key = _identifier(service.get("id"))
        if key in entries:
            raise ValueError("服务标识重复")
        entries[key] = {"id": key, "name": _label(service.get("name"))}
        if "entry" in service:
            entries[key]["entry"] = _filename(service["entry"])
            names.append(service["entry"])
    used = set()
    for page in pages:
        if not isinstance(page, dict) or set(page) - {"file", "service"}:
            raise ValueError("页面声明无效")
        name = _filename(page.get("file"))
        if not re.fullmatch(re.escape(uid) + r"_[a-z0-9_-]+\.html", name):
            raise ValueError(f"页面请命名为 {uid}_页面标识.html，使用小写英文标识")
        names.append(name)
        if "service" in page:
            used.add(_identifier(page["service"]))
    if used != entries.keys():
        raise ValueError("每个服务需由页面引用，且必须在 services 中声明")
    if len(names) > 128 or len({n.lower() for n in names}) != len(names):
        raise ValueError("声明的文件重复或超过 128 个")
    return {"id": uid, "name": _label(spec.get("name")), "version": _label(spec.get("version")),
            "pages": pages, "services": list(entries.values())}, names


@lru_cache(maxsize=128)
def _installed(folder, stamp):
    return _parse(_read(folder, MANIFEST, 65536))[0]


def installed():
    result = []
    for folder in sorted(root().glob("[a-z]*")):
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            stat = (folder / MANIFEST).stat()
            spec = _installed(folder, (stat.st_mtime_ns, stat.st_size))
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


def inspect(folder, dirs=(), *, expected=None):
    from .feeds import has_companion, is_builtin_page

    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError("请选择包含 neos75.json 的插件目录")
    with LOCK:
        raw = _read(folder, MANIFEST, 65536)
        spec, names = _parse(raw)
        dest = root() / spec["id"]
        if dest.exists() or dest.is_symlink():
            raise ValueError("此插件已安装，请先移除旧版")
        digest = hashlib.sha256()
        data = {MANIFEST: raw}
        remaining = MAX_BYTES - len(raw)
        for name in names:
            if name != MANIFEST:
                data[name] = _read(folder, name, remaining)
                remaining -= len(data[name])
            digest.update(hashlib.sha256(data[name]).digest())
        taken = {n.lower() for n in library.widgets(dirs)}
        for item in spec["pages"]:
            page = folder / item["file"]
            if page.stem.lower() in taken or is_builtin_page(page):
                raise ValueError(f"页面名已被使用：{page.stem}")
            if has_companion(page) != ("service" in item):
                raise ValueError(f"{page.name} 的 data-feeds 和清单中的服务声明不一致")
        if expected is None:
            return {**spec, "digest": digest.hexdigest()}
        if expected != digest.hexdigest():
            raise ValueError("插件内容已改变，请重新确认")
        root().mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=root()) as tmp:
            staging = Path(tmp) / spec["id"]
            staging.mkdir()
            for name, content in data.items():
                (staging / name).write_bytes(content)
            staging.rename(dest)
        return spec


def remove(uid, engine):
    from .feeds import companion_id

    with LOCK:
        spec = next((p for p in installed() if p["id"] == _identifier(uid)), None)
        if not spec:
            raise ValueError("插件未安装")
        folder = root() / uid
        files = [folder / p["file"] for p in spec["pages"]]
        selected = {entry.partition("?")[0] for entry in engine.pages()}
        if any(p.stem in selected or str(p.resolve()) in selected for p in files):
            raise ValueError("请先将插件页面从旋钮循环中移除")
        for key in {companion_id(p.resolve()) for p in files}:
            engine.companions.revoke(key)
        with tempfile.TemporaryDirectory(prefix=".remove-", dir=root()) as tmp:
            folder.rename(Path(tmp) / uid)
        return {"ok": True}
