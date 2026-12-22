"""Build relocatable plugin folders. The approval index is part of the application, never a package."""
from __future__ import annotations

import json
import os
import tempfile
from functools import lru_cache
from pathlib import Path

from . import library


def _write(path, content):
    if path.is_symlink():
        raise ValueError(f"拒绝写入链接 {path}")
    if path.is_file() and path.read_bytes() == content:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(content)
    Path(stream.name).chmod(0o644)
    os.replace(stream.name, path)


def _assets(design):
    # Shared page sources are flattened into each independent distribution.
    assets = {}
    for group in ("neos", "widgets"):
        base = design / group
        for path in sorted([*base.glob("*"), *(base / "third_party").rglob("*")]):
            if path.is_file() and path.suffix in {".css", ".js", ".jpg", ".png", ".woff"}:
                key = path.relative_to(design).as_posix()
                assets[key] = path
    return assets


def _collect(path, assets, files):
    if path.name in files:
        return
    if path.suffix not in {".html", ".css", ".js"}:
        files[path.name] = path.read_bytes()
        license_file = path.parent / "LICENSE"
        if license_file.is_file():
            files["LICENSE-" + path.stem + ".txt"] = license_file.read_bytes()
        return
    text = path.read_text(encoding="utf-8")
    files[path.name] = b""
    # Only artwork and fonts are shared with the host. The same URL works in either installation root.
    for group in ("official", "vendor"):
        text = text.replace(f"../{group}/", f"../../design/{group}/")
    for key, target in assets.items():
        if path == target:
            continue
        for ref in ("../" + key, os.path.relpath(target, path.parent).replace(os.sep, "/")):
            if ref in text:
                text = text.replace(ref, target.name)
                _collect(target, assets, files)
    files[path.name] = text.encode()


def _json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


@lru_cache(maxsize=4)
def collections(root):
    """Pages shipped directly with the SDK, independent of plugin installation."""
    design = root / "design"
    manifest = design / "pages.json"
    if not manifest.is_file():
        return {}
    return {key: tuple(design / name for name in names)
            for key, names in json.loads(manifest.read_bytes()).items()}


def library_pages(root, *, strict=False):
    for paths in collections(root).values():
        for path in paths:
            if path.parent not in (root / "design/neos", root / "design/widgets") or path.suffix != ".html":
                raise ValueError(f"无效的内置页面 {path}")
            if path.is_file() and not path.is_symlink():
                yield path
            elif strict:
                raise ValueError(f"缺少内置页面或文件是链接 {path}")


def build(source, output):
    """Compile the source tree once. Never derive executable approval from destination files."""
    from . import contracts, plugins
    design = source / "design"
    assets = _assets(design)
    approvals = {}
    pages, exports = set(), set(contracts.SDK_CAPS)
    for path in library_pages(source, strict=True):
        if path.name in pages:
            raise ValueError(f"页面重复 {path}")
        pages.add(path.name)
        if source != output:
            _write(output / path.relative_to(source), path.read_bytes())
    if source != output:
        _write(output / "design/pages.json", (design / "pages.json").read_bytes())
    for recipe in json.loads((design / "plugins.json").read_bytes()):
        files = {}
        spec = {"schema": 1, "version": "1.0.0", **recipe}
        spec["services"] = [contracts.BUILTINS[cap].service() for cap in recipe["services"]]
        spec["pages"] = []
        for page in recipe.get("pages", []):
            path = design / page
            if path.name in pages:
                raise ValueError(f"页面重复 {page}")
            pages.add(path.name)
            _collect(path, assets, files)
            spec["pages"].append({"file": path.name, **contracts.declarations(path)})
        spec["files"] = sorted(key for key in files if not key.endswith(".html"))
        for service in spec.get("services", []):
            for cap in service["provides"]:
                if cap in exports:
                    raise ValueError(f"系统默认来源重复 {cap}")
                exports.add(cap)
            if entry := service.get("entry"):
                files[entry] = (Path(__file__).parent / entry).read_text(encoding="utf-8").encode()
        files[plugins.MANIFEST] = _json(spec)
        package, names = plugins._parse(files[plugins.MANIFEST], trusted=True)
        uid = package["id"]
        folder = output / "bundled-plugins" / uid
        if uid in approvals or folder.is_symlink() or folder.parent.is_symlink():
            raise ValueError(f"插件目录冲突 {uid}")
        approvals[uid] = plugins.digest(files, names)
        for name in names[1:] + names[:1]:
            _write(folder / name, files[name])
    expected = {p.name for group in ("neos", "widgets") for p in (design / group).glob("*.html")}
    if pages != expected:
        raise ValueError(f"页面清单不完整 {pages ^ expected}")
    if exports != contracts.BUILTINS.keys():
        raise ValueError(f"系统能力清单不完整 {exports ^ contracts.BUILTINS.keys()}")
    _write(output / "plugin-index.json", _json(approvals))
    return approvals


def is_source_tree(root):
    return (root / "design/plugins.json").is_file() and (root / "sdk/src").resolve() == Path(__file__).resolve().parents[2]


@lru_cache(maxsize=4)
def _index(root):
    # Installed apps only read the immutable application index. Source runs build the same artifacts.
    if is_source_tree(root):
        return build(root, root)
    try:
        data = json.loads((root / "plugin-index.json").read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def index():
    return _index(library.ROOT)


def bundled_root():
    index()
    return library.ROOT / "bundled-plugins"
