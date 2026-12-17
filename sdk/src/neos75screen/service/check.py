"""Offline checks and scaffolding for custom pages (no service, no device): load a page in the shared widget renderer, feed it data, and report what would
go wrong on the screen. Used by `neos75ctl check`, `neos75ctl new`, and `neos75ctl custom`."""
from __future__ import annotations

import contextlib
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from ..live import cdp, library, render
from ..live.pacing import MAX_FPS, MIN_FPS
from . import catalog

TEMPLATE = Path(__file__).parent / "templates" / "page.html"
CUSTOM_DIR = library.CUSTOM_DIR
LAYOUTS = ("strip", "full", "blank")
SETTLE_S = 0.6
SAMPLE = {"cpu": 37, "gpu": 52, "mem": 61, "temp": 58, "disk": 34, "net": 12.4, "title": "Aerial Cartography",
          "artist": "Low Tide Orchestra", "album": "Coastlines", "pos": 134, "dur": 338, "playing": True,
          "has_media": True, "kb_battery": 86, "kb_charging": False, "kb_link": 4,
          "lvl_l": 0.42, "lvl_r": 0.31,
          "spec": [.78, .82, .80, .74, .70, .62, .58, .60, .55, .50, .56, .60,
                   .52, .50, .54, .57, .52, .48, .42, .40, .33, .30, .25, .18]}

_FULL_TEMPLATE = """<!doctype html>
<!-- A Néos full-background page for the keyboard screen (480x360). Keeps the official status bar
     (battery, charging dot, Bluetooth / wired / 2.4G) and page pill via ../neos/status.js. -->
<html><head><meta charset="utf-8">
<meta name="screen:title" content="{{TITLE}}">
<meta name="screen:description" content="{{DESCRIPTION}}">
<meta name="screen:options" content='[{"key": "label", "type": "text", "label": "标题", "default": "Overview"}]'>
<link rel="stylesheet" href="../neos/neos.css">
<style>
.content { position: absolute; left: 26px; top: 96px; width: 428px; height: 240px; }
</style></head>
<body{{BODY_ATTRS}}>
<img class="bg" src="../official/jpg/page1_bg.jpg">
<div class="content">
  <div class="pill" style="left:0;top:0" id="label">Overview</div>
  <div class="abs big" style="left:0;top:64px;font-size:88px" id="value">--</div>
  <div class="abs lbl" style="left:4px;top:168px" id="sub"></div>
  <div class="track" style="left:4px;top:206px;width:416px"><i id="bar"></i><b id="knob"></b></div>
</div>
<script src="../widgets/data.js"></script>
<script>
const OPT = new URLSearchParams(location.search);
document.getElementById("label").textContent = OPT.get("label") || "Overview";
window.render = () => {
  const v = Math.round(DATA.cpu);
  value.innerHTML = `${v}<span class="dim" style="font-size:36px">%</span>`;
  sub.textContent = `GPU ${Math.round(DATA.gpu)}%  ·  内存 ${Math.round(DATA.mem)}%  ·  ${DATA.time}`;
  bar.style.width = `${v}%`; knob.style.left = `${v}%`;
};
render();
</script>
<script src="../neos/status.js"></script></body></html>
"""

_BLANK_TEMPLATE = """<!doctype html>
<!-- A full-bleed 480x360 blank canvas page for the keyboard screen. No status bar or page pill by default;
     remove data-pill="off" (or set data-pill="21,20") to show the page number pill. -->
<html><head><meta charset="utf-8">
<meta name="screen:title" content="{{TITLE}}">
<meta name="screen:description" content="{{DESCRIPTION}}">
<meta name="screen:options" content='[{"key": "label", "type": "text", "label": "标题", "default": "ReNeo"}]'>
<link rel="stylesheet" href="../neos/neos.css">
<style>
.wrap { position: absolute; inset: 24px; display: flex; flex-direction: column; justify-content: space-between; }
</style></head>
<body data-status="off" data-pill="off"{{BODY_ATTRS}}>
<div class="wrap">
  <div class="lbl" id="label">ReNeo</div>
  <div class="big chrome-text" style="font-size:108px" id="clock">00:00</div>
  <div class="dim" style="font-size:14px" id="sub"></div>
</div>
<script src="../widgets/data.js"></script>
<script>
const OPT = new URLSearchParams(location.search);
document.getElementById("label").textContent = OPT.get("label") || "ReNeo";
window.render = () => {
  clock.textContent = DATA.time.slice(0, 5);
  sub.textContent = `${DATA.weekday}  ·  ${DATA.month} ${DATA.day}  ·  CPU ${Math.round(DATA.cpu)}%`;
};
render();
</script>
<script src="../neos/status.js"></script></body></html>
"""

_OPTIONS_META_RE = re.compile(r"<meta\s+name=[\"'](?:screen|neos75):options[\"']\s+content=(\"[^\"]*\"|'[^']*')", re.I)
_VARIANTS_META_RE = re.compile(r"<meta\s+name=[\"'](?:screen|neos75):variants[\"']\s+content=(\"[^\"]*\"|'[^']*')", re.I)
_CATEGORY_META_RE = re.compile(r"<meta\s+name=[\"'](?:screen|neos75):category[\"']\s+content=(\"[^\"]*\"|'[^']*')", re.I)
_CREDITS_META_RE = re.compile(r"<meta\s+name=[\"'](?:screen|neos75):(credit|credits)[\"']\s+content=(\"[^\"]*\"|'[^']*')", re.I)


def new_page(name: str, title: str, description: str = "", folder: Path | None = None, force: bool = False,
             layout: str = "strip", fps: float | None = None, audio: bool = False) -> Path:
    """Write a new page from a template (`strip`, `full`, or `blank`) into design/custom (or `folder`)."""
    if not name or not name.replace("_", "").replace("-", "").isalnum() or not name[0].isalpha():
        raise ValueError("name: letters, digits, '_' or '-', starting with a letter")
    if layout not in LAYOUTS:
        raise ValueError(f"layout must be one of: {', '.join(LAYOUTS)}")
    if fps is not None and not MIN_FPS <= fps <= MAX_FPS:
        raise ValueError(f"fps must be between {MIN_FPS} and {MAX_FPS:.2f}")
    folder = folder or library.CUSTOM_DIR
    path = folder / f"{name}.html"
    if path.exists() and not force:
        raise ValueError(f"{path} exists (use --force to overwrite)")
    existing = library.widgets()
    if name in existing and existing[name] != path.resolve():
        raise ValueError(f"a widget named {name!r} already exists: {existing[name]}")
    extra_attrs = (f' data-fps="{fps:g}"' if fps is not None else "") + (" data-audio" if audio else "")
    if layout == "strip":
        html = TEMPLATE.read_text(encoding="utf-8")
    elif layout == "full":
        html = _FULL_TEMPLATE
    else:
        html = _BLANK_TEMPLATE
    html = html.replace("{{BODY_ATTRS}}", extra_attrs)
    html = html.replace("{{TITLE}}", _attr(title)).replace("{{DESCRIPTION}}", _attr(description))
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def delete_page(name: str, folder: Path | None = None) -> Path:
    """Safely delete a custom `.html` page inside `folder` (default: `library.CUSTOM_DIR`)."""
    stem = name[:-5] if name.endswith(".html") else name
    if not stem or "/" in stem or "\\" in stem or ".." in stem:
        raise ValueError(f"invalid page name {name!r}")
    root = (folder or library.CUSTOM_DIR).resolve()
    target = (root / f"{stem}.html").resolve()
    if target.parent != root:
        raise ValueError(f"refusing to delete outside {root}")
    if not target.is_file():
        raise ValueError(f"custom page {stem!r} not found in {root}")
    target.unlink()
    return target


def _attr(text: str) -> str:
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def _format_console_arg(arg: dict) -> str:
    if "value" in arg:
        return str(arg["value"])
    if "description" in arg:
        return str(arg["description"])
    return str(arg.get("type", ""))


def _format_exception(details: dict) -> str:
    exc = details.get("exception") or {}
    return str(exc.get("description") or details.get("text") or "uncaught exception")


def check(entry: str, out: Path | None = None, label: str = "Page 7", dirs=(),  # noqa: ANN001
          sample_overrides: dict | None = None) -> dict:
    """Load `entry` (a widget name or .html path, with optional ?options) in the shared widget renderer;
    returns a report dict: ok, problems, warnings, console, has_update, update_ms, content_size, body, meta, png."""
    widget = library.resolve([entry], dirs)[0]
    meta = catalog.describe(widget.stem, widget.path, dirs)
    problems: list[str] = []
    warnings: list[str] = []
    console: list[str] = []
    failed: list[str] = []
    requests: dict[str, str] = {}
    remote_sheets: dict[str, str] = {}
    remote_fonts: set[str] = set()
    lock = threading.Lock()

    try:
        raw_head = widget.path.read_text(encoding="utf-8", errors="replace")[:65536]
    except OSError:
        raw_head = ""
    prefix = "screen" if 'name="screen:' in raw_head or "name='screen:" in raw_head else "neos75"
    for match in _CATEGORY_META_RE.finditer(raw_head):
        raw_cat = match.group(1)[1:-1].strip().lower()
        if raw_cat and raw_cat not in catalog.CATEGORY_LABELS:
            allowed = ", ".join(catalog.CATEGORY_LABELS)
            warnings.append(f'unknown meta "{prefix}:category": {raw_cat!r} (expected one of: {allowed})')
    for match in _OPTIONS_META_RE.finditer(raw_head):
        raw_json = match.group(1)[1:-1].replace("&quot;", '"')
        try:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, list):
                problems.append(f'meta "{prefix}:options" must be a JSON array')
        except ValueError as exc:
            problems.append(f'invalid JSON in meta "{prefix}:options": {exc}')
    for match in _VARIANTS_META_RE.finditer(raw_head):
        raw_json = match.group(1)[1:-1].replace("&quot;", '"')
        try:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, list):
                problems.append(f'meta "{prefix}:variants" must be a JSON array')
        except ValueError as exc:
            problems.append(f'invalid JSON in meta "{prefix}:variants": {exc}')
    for match in _CREDITS_META_RE.finditer(raw_head):
        tag_name = f"{prefix}:{match.group(1).lower()}"
        raw_val = match.group(2)[1:-1].replace("&quot;", '"').replace("&#39;", "'").strip()
        if not raw_val:
            continue
        if raw_val[0] in "[{":
            try:
                parsed = json.loads(raw_val)
            except ValueError as exc:
                warnings.append(f'invalid JSON in meta "{tag_name}": {exc}')
                continue
            items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else None)
            if items is None:
                warnings.append(f'meta "{tag_name}" JSON must be an object or array')
                continue
            for item in items:
                if isinstance(item, dict) and item.get("url") and not catalog.sanitize_credit_url(item.get("url")):
                    warnings.append(f'ignored non-HTTPS credit url in meta "{tag_name}": {item.get("url")!r}')

    def on_event(method: str, params: dict) -> None:
        with lock:
            if method == "Runtime.consoleAPICalled":
                kind = params.get("type")
                if kind in ("error", "warning"):
                    text = " ".join(_format_console_arg(a) for a in params.get("args", []))
                    console.append(f"{kind}: {text}")
            elif method == "Log.entryAdded":
                entry_obj = params.get("entry") or {}
                level = entry_obj.get("level")
                if level in ("error", "warning"):
                    console.append(f"{level}: {entry_obj.get('text', '')}")
            elif method == "Runtime.exceptionThrown":
                details = params.get("exceptionDetails") or {}
                problems.append(f"script error: {_format_exception(details)}")
            elif method == "Network.requestWillBeSent":
                req_id = params.get("requestId")
                req_url = (params.get("request") or {}).get("url")
                if req_id and req_url:
                    requests[req_id] = req_url
                    if req_url.startswith(("http://", "https://")):
                        parts = urlsplit(req_url)
                        if params.get("type") == "Font" or (params.get("type") == "Stylesheet" and
                                re.search(r"font|typekit|misans", (parts.netloc + parts.path).lower())):
                            remote_fonts.add(req_url)
            elif method == "CSS.styleSheetAdded":
                sheet = params["header"]
                if sheet["sourceURL"].startswith(("http://", "https://")):
                    remote_sheets[sheet["styleSheetId"]] = sheet["sourceURL"]
            elif method == "Network.loadingFailed":
                if params.get("canceled"):
                    return
                req_id = params.get("requestId", "")
                req_url = requests.get(req_id, req_id)
                err_text = params.get("errorText") or ""
                failed.append(f"{req_url} ({err_text})" if err_text else req_url)

    sample = {"now": time.time() * 1000, "page_label": label, **SAMPLE, **(sample_overrides or {})}
    with contextlib.closing(render.launch(["--allow-file-access-from-files",
                                        "--autoplay-policy=no-user-gesture-required"])) as browser:
        page = browser.new_page(width=480, height=360, scale=1)
        try:
            page.on(on_event)
            page.send("Runtime.enable")
            page.send("Log.enable")
            page.send("Network.enable")
            page.send("DOM.enable")
            page.send("CSS.enable")
            render.open_widget(page, widget.url, timeout=20)
            try:
                page.wait_for_function("document.fonts && document.fonts.status === 'loaded'", timeout=5)
            except Exception:  # noqa: BLE001
                warnings.append("web fonts still loading after 5 s")
            has_update = bool(page.evaluate("() => (typeof window.screenUpdate === 'function' || typeof window.neos75Update === 'function')"))
            if not has_update:
                warnings.append("no window.screenUpdate: the page gets no live data (include ../widgets/data.js)")
            t0 = time.monotonic()
            try:
                render.update_widget(page, sample)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"screen update threw: {exc}")
            update_ms = round((time.monotonic() - t0) * 1000, 1)
            if SETTLE_S > 0:
                render.wait_for_paint(page, SETTLE_S)
            size = page.evaluate("() => [document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
            if size[0] > 480 or size[1] > 360:
                warnings.append(f"content is {size[0]}x{size[1]}: anything outside 480x360 is cut off")
            broken_imgs = page.evaluate(
                "() => Array.from(document.images)"
                ".filter(i => i.getAttribute('src') && (!i.complete || i.naturalWidth === 0))"
                ".map(i => i.getAttribute('src'))"
            ) or []
            for src in broken_imgs:
                problems.append(f"broken image: {src}")
            body_info = page.evaluate(
                "() => ({fps: document.body.dataset.fps || null, max_fps: document.body.dataset.maxFps || null, "
                "quality: document.body.dataset.quality || null, "
                "audio: 'audio' in document.body.dataset, status: document.body.dataset.status || 'on', "
                "pill: document.body.dataset.pill || '21,20'})"
            ) or {}
            png = page.screenshot()
            if has_update and sample_overrides is None:
                idle = {**sample, "has_media": False, "playing": False, "title": "", "artist": "",
                        "album": "", "app": "", "pos": 0, "dur": 0}
                try:
                    render.update_widget(page, idle)
                    w, h = page.evaluate("() => [document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
                    if w > 480 or h > 360:
                        warnings.append(f"idle content is {w}x{h}: anything outside 480x360 is cut off")
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"idle screen update threw: {exc}")
            with lock:
                sheets = remote_sheets.copy()
            for sheet_id, url in sheets.items():
                with contextlib.suppress(cdp.CDPError):
                    css = page.send("CSS.getStyleSheetText", {"styleSheetId": sheet_id})["text"]
                    if "@font-face" in css.lower():
                        with lock:
                            remote_fonts.add(url)
        finally:
            page.close()

    with lock:
        for url in sorted(remote_fonts):
            warnings.append(f"远程字体资源 {url}：请将字体样式表和字形文件随页面离线分发")
        failed_copy = list(failed)
        console_copy = list(console)
        problems_copy = list(problems)
    for url in failed_copy:
        problems_copy.append(f"failed to load {url}")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(png)
    if meta["title"] == widget.stem:
        warnings.append('no <meta name="screen:title">: the app shows the file name')
    return {"ok": not problems_copy, "entry": entry, "path": str(widget.path), "url": widget.url,
            "problems": problems_copy, "warnings": warnings, "console": console_copy, "has_update": has_update,
            "update_ms": update_ms, "content_size": size, "body": body_info, "meta": meta,
            "png": str(out) if out else None}

