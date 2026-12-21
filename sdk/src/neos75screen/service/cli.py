"""`screenctl`: control the screen service from a terminal or an agent. Every command takes `--json` for
machine-readable output (one JSON document; `events` prints one JSON object per line).

Pages are numbered as on the screen: from Page 7 by default or Page 1 when skipping stock pages. Commands that change
the page selection work without the service too (they edit the selection file, which a running service
follows); everything about the live screen needs `neos75d`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote

from .. import keycodes, via
from ..live import library
from . import catalog
from .client import ApiFailure, Client, ServiceUnavailable
from .paths import Settings, data_dir, pages_file

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NO_SERVICE = 0, 1, 2, 3


class CliError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.code = code


def _client(required: bool = True) -> Client | None:
    try:
        return Client.discover()
    except ServiceUnavailable as exc:
        if required:
            raise CliError(f"{exc}. Start it with `neos75d` (or the desktop app).", EXIT_NO_SERVICE) from exc
        return None


def _out(args: argparse.Namespace, data: object, text: str | None = None) -> None:
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    elif text is not None:
        print(text)


# --- status --------------------------------------------------------------------------------------------

RUNNER = {"stopped": "已停止", "starting": "启动中", "running": "运行中", "waiting": "等待设备", "stopping": "停止中",
          "error": "出错"}
DEVICE = {"idle": "未占用", "connecting": "连接中", "connected": "已连接", "absent": "未找到", "error": "出错"}
LINK = {"bluetooth": "蓝牙", "2.4g": "2.4G", "wired": "有线", "unknown": "未知"}


def cmd_status(args: argparse.Namespace) -> None:
    api = _client(required=False)
    if api is None:
        settings = Settings.load()
        data = {
            "service": None,
            "pages": _offline_selection(library.load(pages_file()), settings),
            "settings": settings.to_dict(),
            "paths": {
                "root": str(library.ROOT),
                "custom_dir": str(library.CUSTOM_DIR),
                "data_dir": str(data_dir()),
            },
        }
        _out(args, data, "服务未运行（neos75d）。\n" + _pages_text(data["pages"]))
        return
    s = api.get("/api/status")
    r, d, k = s["runner"], s["device"], s["keyboard"]
    dev_label = "已连接（原厂固件）" if d.get("state") == "connected" and d.get("realtime") is False else DEVICE.get(d["state"], d["state"])
    lines = [f"服务     pid {s['service']['pid']}  端口 {s['service']['port']}{'  （模拟设备，未连接键盘）' if s['service']['fake'] else ''}",
             f"设备     {dev_label}{'  型号 ' + d['model'] if d.get('model') else ''}"
             + (f"  ({d['error']})" if d.get("error") else ""),
             f"运行     {RUNNER.get(r['state'], r['state'])}  {r['fps']} fps  已发送 {r['frames']} 帧"
             + (f"  当前 {r['label']} {r['page']}" if r.get("page") else "")
             + ("" if r.get("visible") is None else ("  屏幕显示中" if r["visible"] else "  屏幕在原厂页"))
             + (f"  ({r['error']})" if r.get("error") else "")]
    if s["service"]["fake"]:
        lines.insert(0, "*** 模拟设备：以下不是你键盘的真实数据 ***")
    sim = "（模拟值）" if k.get("simulated") else ""
    if k.get("reported"):
        lines.append(f"键盘     电量 {k['battery']}%{sim}{'  充电中' if k.get('charging') else ''}  {LINK.get(k.get('connection'), '')}")
    else:
        lines.append("键盘     无状态" + ("（模拟设备没有键盘）" if k.get("simulated") else ""))
    _out(args, s, "\n".join(lines) + "\n" + _pages_text(s["pages"]))


def _pages_text(pages: list[dict]) -> str:
    rows = [f"  {p['label']:8} {p['entry']}  —  {p['title']}" for p in pages]
    return "旋钮页面\n" + "\n".join(rows)


# --- library and selection -------------------------------------------------------------------------------

def cmd_widgets(args: argparse.Namespace) -> None:
    api = _client(required=False)
    items = api.get("/api/widgets") if api else catalog.widgets(Settings.load().dirs)
    if args.group:
        items = [w for w in items if w["group"] == args.group]
    if getattr(args, "category", None):
        if args.category == "custom":
            items = [w for w in items if w.get("category") == "custom" or w["group"] in ("custom", "extra")]
        else:
            items = [w for w in items if w.get("category") == args.category]
    if args.search:
        q = args.search.lower()
        items = [w for w in items if q in w["name"].lower() or q in w["title"].lower()
                 or q in (w.get("description") or "").lower()
                 or q in (w.get("category") or "").lower()
                 or q in (w.get("category_label") or "").lower()]
    def _tag(w: dict) -> str:
        cat = w.get("category_label") or w.get("category") or w["group"]
        if w["group"] == "classic":
            return f"{cat} · 经典"
        if w["group"] == "custom" and w.get("category") != "custom":
            return f"{cat} · 我的页面"
        return cat
    text = "\n".join(f"{w['name']:20} {w['title']}  [{_tag(w)}]"
                     + (f"  选项: {', '.join(o['key'] for o in w['options'])}" if w["options"] else "")
                     for w in items)
    _out(args, items, text)


def _offline_selection(entries: list[str], settings: Settings) -> list[dict]:
    return catalog.selection(entries, settings.dirs, skip_stock_pages=settings.skip_stock_pages)


def _selection(api: Client | None) -> list[dict]:
    if api is not None:
        return api.get("/api/pages")
    return _offline_selection(library.load(pages_file()), Settings.load())


def _save(api: Client | None, entries: list[str]) -> list[dict]:
    if api is not None:
        return api.put("/api/pages", {"pages": entries})
    settings = Settings.load()
    library.save(pages_file(), entries, settings.dirs)
    return _offline_selection(entries, settings)


def _slot(value: str, pages: list[dict], insert: bool = False) -> int:
    """Resolve a displayed page number or an entry name against the same selection snapshot."""
    text = value.strip().lower().removeprefix("page").strip()
    if text.isdigit():
        first = pages[0]["position"]
        index = int(text) - first
        limit = len(pages) + (1 if insert else 0)
        if not 0 <= index < limit:
            raise CliError(f"page {value}: your pages are Page {first}..Page {first + limit - 1}", EXIT_USAGE)
        return index
    entries = [p["entry"] for p in pages]
    if value in entries:
        return entries.index(value)
    matches = [i for i, e in enumerate(entries) if catalog.split(e)[0] == value]
    if len(matches) == 1:
        return matches[0]
    raise CliError(f"{value!r} is not in the selection", EXIT_USAGE)


def cmd_pages(args: argparse.Namespace) -> None:
    api = _client(required=False)
    pages = _selection(api)
    entries = [p["entry"] for p in pages]
    action = args.action
    if action == "show":
        _out(args, pages, _pages_text(pages))
        return
    if action == "set":
        new = [n for arg in args.items for n in arg.split(",") if n]
    elif action == "add":
        if len(args.items) != 1:
            raise CliError("pages add ENTRY [--at PAGE]", EXIT_USAGE)
        at = _slot(args.at, pages, insert=True) if args.at else len(entries)
        new = entries[:at] + [args.items[0]] + entries[at:]
    elif action == "remove":
        if len(args.items) != 1:
            raise CliError("pages remove PAGE|ENTRY", EXIT_USAGE)
        new = list(entries)
        new.pop(_slot(args.items[0], pages))
    elif action == "move":
        if len(args.items) != 2:
            raise CliError("pages move PAGE TO_PAGE", EXIT_USAGE)
        new = list(entries)
        item = new.pop(_slot(args.items[0], pages))
        new.insert(_slot(args.items[1], pages), item)
    elif action == "replace":
        if len(args.items) != 2:
            raise CliError("pages replace PAGE ENTRY", EXIT_USAGE)
        index = _slot(args.items[0], pages)
        new = list(entries)
        new[index] = args.items[1]
    elif action == "options":
        if not args.items:
            raise CliError("pages options PAGE key=value ...", EXIT_USAGE)
        index = _slot(args.items[0], pages)
        page = pages[index]
        name, options = page["name"], page["options"]
        for pair in args.items[1:]:
            key, sep, value = pair.partition("=")
            if not sep:
                raise CliError(f"option {pair!r}: use key=value (empty value removes it)", EXIT_USAGE)
            options[key] = value
        new = list(entries)
        new[index] = catalog.join(name, options)
    else:
        raise CliError(f"unknown action {action}", EXIT_USAGE)
    try:
        pages = _save(api, new)
    except ApiFailure as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    _out(args, pages, _pages_text(pages) + ("" if api else "\n（服务未运行：已写入选择文件）"))


# --- previews and the live screen ------------------------------------------------------------------------

def cmd_preview(args: argparse.Namespace) -> None:
    out = Path(args.output or f"{catalog.split(args.entry)[0]}.png")
    api = None if args.offline else _client(required=False)
    if api is not None:
        png = api.preview(args.entry, label=args.label, width=args.width, fresh=args.fresh)
    else:
        from .preview import Previewer, thumbnail
        settings = Settings.load()
        label = args.label if args.label is not None else library.page_label(0, skip_stock_pages=settings.skip_stock_pages)
        previewer = Previewer(None, settings.dirs, log=lambda *_: None)
        try:
            png = thumbnail(previewer.render(args.entry, label=label), args.width)
        finally:
            previewer.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png)
    _out(args, {"entry": args.entry, "png": str(out.resolve()), "bytes": len(png)}, f"{out.resolve()}")


def cmd_screenshot(args: argparse.Namespace) -> None:
    api = _client()
    try:
        jpeg = api.request("GET", "/api/screen.jpg", raw=True)
    except ApiFailure as exc:
        raise CliError(str(exc)) from exc
    out = Path(args.output or "screen.jpg")
    out.write_bytes(jpeg)
    _out(args, {"jpg": str(out.resolve()), "bytes": len(jpeg)}, str(out.resolve()))


def cmd_page5(args: argparse.Namespace) -> None:
    api = _client()
    payload: dict[str, object] = {
        "path": str(Path(args.file).expanduser().resolve()),
        "fit": args.fit,
        "quality": args.quality,
        "max_frames": args.max_frames,
        "speed": args.speed,
        "start_s": args.start,
        "max_duration_s": args.duration,
    }
    if args.fps is not None:
        payload["max_fps"] = args.fps
    try:
        res = api.post("/api/screen/page5", payload, timeout=300.0)
    except ApiFailure as exc:
        raise CliError(str(exc)) from exc
    kb = res.get("bytes", 0) / 1024
    if res.get("mode") == "animated":
        dur = (res.get("duration_ms") or 0) / 1000
        clip_note = "（已截取片段）" if res.get("clipped") else ""
        msg = (f"已写入键盘 Page 5 动图{clip_note}：{res.get('frames')} 帧 · {dur:.1f} s · "
               f"{res.get('width')}×{res.get('height')} · 画质 {res.get('quality')} · {kb:.1f} KB")
    else:
        msg = f"已写入键盘 Page 5 静图：{res.get('width')}×{res.get('height')} · {kb:.1f} KB"
    _out(args, res, msg)


def cmd_runner(args: argparse.Namespace) -> None:
    api = _client()
    result = api.post(f"/api/runner/{args.command}")
    _out(args, result, f"{RUNNER.get(result['runner']['state'], result['runner']['state'])}")


def cmd_shutdown(args: argparse.Namespace) -> None:
    api = _client()
    result = api.post("/api/shutdown")
    _out(args, result, "已请求停止服务")


def cmd_media(args: argparse.Namespace) -> None:
    """Optional macOS system media source: install, uninstall or show its state."""
    from ..live import system_media
    api = _client(required=False)
    action = args.media_action
    try:
        if action == "status":
            data = api.get("/api/media/system") if api is not None else system_media.status()
        elif api is not None:
            data = api.post("/api/media/system", {"source": args.source} if args.source else {}) \
                if action == "install" else api.delete("/api/media/system")
        else:
            data = system_media.install(args.source) if action == "install" else system_media.uninstall()
    except (RuntimeError, ValueError) as exc:
        raise CliError(str(exc), EXIT_ERROR) from exc
    if not data.get("installed"):
        text = "系统媒体信息：未启用（媒体源回退 Apple Music / Spotify）"
    elif data.get("healthy") is False:
        text = "系统媒体信息：已启用，但自检未通过（运行时回退 Apple Music / Spotify）"
    else:
        version = f" {data['version']}" if data.get("version") else ""
        text = f"系统媒体信息：已启用{version}（读取所有播放器）"
    _out(args, data, text)


def cmd_settings(args: argparse.Namespace) -> None:
    api = _client(required=False)
    changes = {}
    for pair in args.pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise CliError(f"{pair!r}: use key=value", EXIT_USAGE)
        try:
            changes[key] = json.loads(value)
        except ValueError:
            changes[key] = value
    if api is not None:
        settings = api.put("/api/settings", changes) if changes else api.get("/api/settings")
    else:
        current = Settings.load()
        if changes:
            current.update(changes)
            current.save()
        settings = current.to_dict()
    _out(args, settings, "\n".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in settings.items()))


def cmd_events(args: argparse.Namespace) -> None:
    api = _client()
    kinds = set(args.type.split(",")) if args.type else None
    seen = 0
    try:
        for event in api.events():
            if kinds and event["type"] not in kinds:
                continue
            print(json.dumps(event, ensure_ascii=False, default=str), flush=True)  # always JSON lines
            seen += 1
            if args.count and seen >= args.count:
                return
    except KeyboardInterrupt:
        pass


def cmd_knob(args: argparse.Namespace) -> None:
    api = _client()
    direction = {"next": 1, "prev": -1, "press": 0}[args.direction]
    try:
        result = api.post("/api/knob", {"direction": direction})
    except ApiFailure as exc:
        raise CliError(str(exc)) from exc
    _out(args, result, "ok")


def cmd_knobs(args: argparse.Namespace) -> None:
    """Show or change what the two knobs do (`knobmap`): through the service if it runs, else the file."""
    from .. import knobmap
    from .paths import knobs_file
    api = _client(required=False)
    config = api.get("/api/knobs")["config"] if api is not None else knobmap.load(knobs_file())
    items = list(args.items)
    if args.action == "set":
        if len(items) < 2 or "." not in items[0]:
            raise CliError("use: knobs set KNOB.GESTURE ACTION [SHORTCUT | TARGET]", EXIT_USAGE)
        knob, _, gesture = items[0].partition(".")
        if knob not in knobmap.KNOBS or gesture not in knobmap.GESTURES:
            raise CliError(f"{items[0]}: knob is screen|volume, gesture is {'|'.join(knobmap.GESTURES)}", EXIT_USAGE)
        action = items[1]
        entry: dict = {"action": action}
        needs = knobmap.ACTIONS.get(action, (None, None, None))[2]
        if needs:
            if len(items) < 3:
                raise CliError(f"{action} needs a {'shortcut' if needs == 'keys' else 'program, file or URL'}",
                               EXIT_USAGE)
            entry[needs] = " ".join(items[2:])
        config[knob][gesture] = entry
    elif args.action == "reset":
        if items:
            for item in items:
                knob, _, gesture = item.partition(".")
                if knob not in knobmap.KNOBS or gesture not in knobmap.GESTURES:
                    raise CliError(f"{item}: not a knob gesture", EXIT_USAGE)
                config[knob][gesture] = {"action": "default"}
        else:
            config = knobmap.default_config()
    elif args.action in ("on", "off"):
        config["enabled"] = args.action == "on"
    if args.action != "show":
        config = knobmap.validate(config)
        config = api.put("/api/knobs", {"config": config})["config"] if api is not None \
            else knobmap.save(knobs_file(), config)
    labels = {a: label for a, (label, _, _) in knobmap.ACTIONS.items()}
    lines = [f"自定义动作：{'开' if config['enabled'] else '关'}" + ("" if api is not None else "（服务未运行，下次启动生效）")]
    for knob in knobmap.KNOBS:
        lines.append(knobmap.KNOB_LABELS[knob])
        for gesture in knobmap.GESTURES:
            entry = config[knob][gesture]
            text = labels[entry["action"]]
            if entry["action"] == "default":
                text += f"（{knobmap.DEFAULT_MEANING.get((knob, gesture), '同普通转动')}）"
            extra = entry.get("keys") or entry.get("target")
            lines.append(f"  {knob}.{gesture:<9} {knobmap.GESTURE_LABELS[gesture]:<8} {text}{'  ' + extra if extra else ''}")
    _out(args, config, "\n".join(lines))


def cmd_log(args: argparse.Namespace) -> None:
    api = _client()
    lines = api.get("/api/log")[-args.lines:]
    import time
    _out(args, lines, "\n".join(f"{time.strftime('%H:%M:%S', time.localtime(l['time']))} {l['message']}" for l in lines))


# --- widget feeds ----------------------------------------------------------------------------------------

def _parse_window_spec(spec: str) -> dict:
    parts = [p.strip() for p in spec.split(":", 2)]
    if len(parts) < 2 or not parts[0]:
        raise CliError(f"window {spec!r}: use LABEL:USED[:RESET]", EXIT_USAGE)
    try:
        used = float(parts[1])
    except ValueError as exc:
        raise CliError(f"window {spec!r}: USED must be a number", EXIT_USAGE) from exc
    item: dict = {"label": parts[0], "used": int(used) if used.is_integer() else used}
    if len(parts) == 3 and parts[2]:
        item["reset"] = parts[2]
    return item


def cmd_feed_list(args: argparse.Namespace) -> None:
    api = _client()
    data = api.get("/api/widget/feeds")
    topics = data.get("topics") or {}
    lines = [
        f"  {name:18} [{meta.get('kind', '')}]  state={meta.get('state')}  rev={meta.get('rev')}"
        for name, meta in topics.items()
    ]
    _out(args, data, "\n".join(lines) if lines else "（暂无数据频道）")


def _read_stdin_json() -> object:
    raw_stdin = sys.stdin.read()
    if not raw_stdin.strip():
        raise CliError("standard input is empty", EXIT_USAGE)
    try:
        return json.loads(raw_stdin)
    except ValueError as exc:
        raise CliError(f"invalid JSON from stdin: {exc}", EXIT_USAGE) from exc


def _parse_json_object_arg(raw: str, flag_name: str) -> dict[str, object]:
    parsed = _parse_json_or_file(raw)
    if not isinstance(parsed, dict):
        raise CliError(f"{flag_name} must be a JSON object", EXIT_USAGE)
    return parsed


def _parse_kv_pairs(pairs: list[str], hint: str = "use key=value") -> dict[str, object]:
    out: dict[str, object] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise CliError(f"{pair!r}: {hint}", EXIT_USAGE)
        if value == "":
            out[key] = ""
        else:
            try:
                out[key] = json.loads(value)
            except ValueError:
                out[key] = value
    return out


def cmd_feed_push(args: argparse.Namespace) -> None:
    api = _client()
    payload: dict = {}

    def _merge(loaded: object) -> None:
        if isinstance(loaded, dict):
            payload.update(loaded)
        else:
            payload["data"] = loaded

    if args.payload:
        _merge(_parse_json_or_file(args.payload))
    for raw_json in (getattr(args, "feed_json_flags", None) or ()):
        if isinstance(raw_json, str):
            _merge(_parse_json_or_file(raw_json))
    if getattr(args, "stdin", False):
        _merge(_read_stdin_json())
    for key in ("source", "project", "state", "title", "progress", "ttl", "quota_ttl", "mode", "sub"):
        if (val := getattr(args, key, None)) is not None:
            payload[key] = val
    if args.window:
        payload["windows"] = [_parse_window_spec(w) for w in args.window]
    if args.replace:
        payload["replace"] = True
    res = api.put(f"/api/widget/feeds/{quote(args.channel, safe=':')}", payload)
    _out(args, res, f"已更新频道 {res['channel']}（rev {res['rev']}，state={res['state']}）")


def cmd_feed_clear(args: argparse.Namespace) -> None:
    api = _client()
    path = f"/api/widget/feeds/{quote(args.channel, safe=':')}" + (f"?part={quote(args.part)}" if args.part else "")
    res = api.delete(path)
    _out(args, res, f"已清除频道 {res['channel']}（rev {res['rev']}，state={res['state']}）")


# --- capabilities ----------------------------------------------------------------------------------------

def cmd_plugin(args: argparse.Namespace) -> None:
    from ..live import plugins

    op = args.plugin_cmd
    try:
        if op in ("new", "check", "install"):
            folder = Path(args.folder).expanduser().resolve()
            if op == "new":
                plugins.scaffold(folder, args.template)
            if op == "install":
                api = _client()
                body = {"folder": str(folder)}
                preview = api.post("/api/plugins/inspect", body)
                result = api.post("/api/plugins/install", {**body, "digest": preview["digest"]})
            else:
                spec, _, digest = plugins.bundle(folder)
                result = {**spec, "digest": digest, "folder": str(folder)}
        elif op == "list":
            result = _client().get("/api/plugins")
        else:
            uid = plugins.identifier(args.id)
            path = "/api/plugins/" + uid
            if op in ("dependencies", "logs"):
                result = _client().get(path + "/" + op)
            else:
                result = _client().delete(path) if op == "remove" else _client().post(path + "/" + op)
    except OSError as exc:
        raise ValueError(f"无法访问插件文件：{exc}") from exc
    _out(args, result, json.dumps(result, ensure_ascii=False, indent=2))


def cmd_capability_list(args: argparse.Namespace) -> None:
    data = _client().get("/api/capabilities")
    if args.capability_cmd in ("describe", "providers"):
        matches = [c for c in data["contracts"] if args.name in (c["id"], c["alias"])]
        if len(matches) != 1:
            raise CliError("能力不存在或版本不明确，请通过 capability list 查看完整标识", EXIT_USAGE)
        contract = matches[0]
        if args.capability_cmd == "providers":
            contract = {k: contract[k] for k in ("id", "providers", "selected")}
        _out(args, contract, json.dumps(contract, ensure_ascii=False, indent=2))
        return
    lines = [
        f"  {cap['name']:14} {cap.get('title', ''):10} [{'开启' if cap.get('enabled') else '关闭'}]  state={cap.get('state')}"
        + (f"  active={','.join(cap['active_keys'])}" if cap.get("active_keys") else "")
        + (f"  error={cap['error']}" if cap.get("error") else "")
        for cap in (data.get("capabilities") or [])
    ]
    _out(args, data, "\n".join(lines) if lines else "（暂无已注册能力）")


def cmd_capability_set(args: argparse.Namespace) -> None:
    if not args.pairs:
        raise CliError("capability set NAME key=value ...", EXIT_USAGE)
    res = _client().put(f"/api/capabilities/{quote(args.name, safe='')}", _parse_kv_pairs(args.pairs))
    _out(args, res, f"已更新能力 {res['name']}（{'开启' if res.get('enabled') else '关闭'}，state={res.get('state')}）")


def cmd_capability_refresh(args: argparse.Namespace) -> None:
    res = _client().post(f"/api/capabilities/{quote(args.name, safe='')}/refresh")
    _out(args, res, f"已刷新能力 {res['name']}（state={res.get('state')}）")


def cmd_capability_clear(args: argparse.Namespace) -> None:
    res = _client().post(f"/api/capabilities/{quote(args.name, safe='')}/clear")
    _out(args, res, f"已清空能力 {res['name']}（state={res.get('state')}）")


def cmd_capability_action(args: argparse.Namespace) -> None:
    payload: dict[str, object] = {"action": args.action}
    if args.params:
        payload["params"] = _parse_json_object_arg(args.params, "--params")
    res = _client().post(f"/api/capabilities/{quote(args.name, safe='')}/action", payload)
    _out(args, res, f"已执行 {res['name']}.{res['action']}")


def cmd_screen_action(args: argparse.Namespace) -> None:
    target = args.target.strip()
    if not target:
        raise CliError("action or trigger is required", EXIT_USAGE)
    payload: dict[str, object] = {"trigger": target} if ":" in target else {"action": target}
    if args.params:
        payload["params"] = _parse_json_object_arg(args.params, "--params")
    res = _client().post("/api/screen/action", payload)
    _out(args, res, f"已触发当前页面动作：{res.get('action')}" if res.get("dispatched") else f"当前页面未响应动作：{target}")


def cmd_screen_backlight(args: argparse.Namespace) -> None:
    raw = str(args.level).strip().lower()
    if raw in ("auto", "restore", "reset", "stock"):
        payload: dict[str, object] = {"percent": None}
    else:
        try:
            pct = int(raw)
        except ValueError as exc:
            raise CliError("level must be 0..100 or auto|restore", EXIT_USAGE) from exc
        if not 0 <= pct <= 100:
            raise CliError("level must be 0..100 or auto|restore", EXIT_USAGE)
        payload = {"percent": pct}
    res = _client().put("/api/screen/backlight", payload)
    mode = "实时覆盖（仅 RAM，无刷写）" if res.get("override") else "已恢复原厂亮度"
    _out(args, res, f"屏幕背光：{res.get('percent')}% · {mode}")


def cmd_screen_diag(args: argparse.Namespace) -> None:
    d = _client().get("/api/screen/diag")
    bl_mode = "实时覆盖" if d.get("backlight_override") else "原厂"
    lines = [
        f"直驱双缓冲  {'开启' if d.get('direct_fb') else '关闭'}  LCD={d.get('lcd_l0_addr')}  front={d.get('front_addr')}  flips={d.get('flips')}",
        f"DMA2D 计数  {d.get('dma2d_ops')}  队列溢出={d.get('overflow_count')}  RX峰值={d.get('ring_peak')}/64  TX峰值={d.get('tx_peak')}/32",
        f"背光状态    当前 {d.get('backlight_percent')}%（{bl_mode}）  原厂基准 {d.get('stock_backlight_percent')}%",
    ]
    _out(args, d, "\n".join(lines))


def _parse_state_body(args: argparse.Namespace) -> dict[str, object]:
    data: dict[str, object] = {}
    has_wrapper = has_payload = False
    raw_items = list(getattr(args, "items", None) or ())

    def _merge_obj(loaded: object, err_msg: str) -> None:
        nonlocal has_wrapper, has_payload
        if not isinstance(loaded, dict):
            raise CliError(err_msg, EXIT_USAGE)
        has_payload = True
        if "data" in loaded and set(loaded) <= {"data", "rules"}:
            has_wrapper = True
        data.update(loaded)

    if getattr(args, "stdin", False):
        _merge_obj(_read_stdin_json(), "state payload from stdin must be a JSON object")
    if len(raw_items) == 1 and raw_items[0].startswith(("{", "@")):
        _merge_obj(_parse_json_or_file(raw_items[0]), "state payload must be a JSON object")
    elif raw_items:
        data.update(_parse_kv_pairs(raw_items, "use JSON object or key=value"))
        has_payload = True

    rules_arg = getattr(args, "rules", None)
    if rules_arg is not None:
        parsed_rules = _parse_json_or_file(rules_arg)
        if parsed_rules is not None and not isinstance(parsed_rules, dict):
            raise CliError("--rules must be a JSON object", EXIT_USAGE)
        if has_wrapper:
            data["rules"] = parsed_rules
            return data
        return {"data": data, "rules": parsed_rules} if has_payload else {"rules": parsed_rules}
    if not has_payload:
        raise CliError("state payload is required (JSON object, @file.json, key=value, or --stdin)", EXIT_USAGE)
    return data


def cmd_state_get(args: argparse.Namespace) -> None:
    res = _client().get(f"/api/widget/state/{quote(args.namespace, safe='')}")
    text = json.dumps(res.get("data", {}), ensure_ascii=False, indent=2) if res.get("exists") else f"状态 {args.namespace} 不存在"
    _out(args, res, text)


def cmd_state_set(args: argparse.Namespace) -> None:
    res = _client().put(f"/api/widget/state/{quote(args.namespace, safe='')}", _parse_state_body(args))
    _out(args, res, f"已保存状态 {res['namespace']}")


def cmd_state_patch(args: argparse.Namespace) -> None:
    res = _client().request("PATCH", f"/api/widget/state/{quote(args.namespace, safe='')}", _parse_state_body(args))
    _out(args, res, f"已更新状态 {res['namespace']}")


def cmd_state_clear(args: argparse.Namespace) -> None:
    res = _client().delete(f"/api/widget/state/{quote(args.namespace, safe='')}")
    _out(args, res, f"已清除状态 {res['namespace']}")


# --- writing and managing custom pages -------------------------------------------------------------------

def _effective_custom_dir(api: Client | None) -> Path:
    """Prefer explicit NEOS75_CUSTOM; otherwise follow the running service's custom_dir if reachable."""
    if os.environ.get("NEOS75_CUSTOM") or api is None:
        return library.CUSTOM_DIR
    try:
        raw = api.get("/api/status").get("paths", {}).get("custom_dir")
        if isinstance(raw, str) and raw:
            return Path(raw)
    except Exception:  # noqa: BLE001
        pass
    return library.CUSTOM_DIR


def cmd_new(args: argparse.Namespace) -> None:
    from .check import new_page
    folder = Path(args.folder) if args.folder else _effective_custom_dir(_client(required=False))
    try:
        path = new_page(args.name, args.title or args.name, args.description or "",
                        folder, args.force,
                        layout=args.layout, fps=args.fps, audio=args.audio)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    _out(args, {"name": args.name, "layout": args.layout, "path": str(path)}, str(path))


def _extra_dirs(api) -> list[str]:
    # A running service may have a different settings schema than this CLI.
    return api.get("/api/settings").get("extra_dirs", []) if api is not None else Settings.load().extra_dirs


def cmd_check(args: argparse.Namespace) -> None:
    from .check import check
    overrides = None
    if args.data:
        try:
            overrides = json.loads(args.data)
        except ValueError as exc:
            raise CliError(f"--data must be valid JSON: {exc}", EXIT_USAGE) from exc
        if not isinstance(overrides, dict):
            raise CliError("--data must be a JSON object", EXIT_USAGE)
    api = _client(required=False)
    extra_dirs = [Path(d) for d in _extra_dirs(api)]
    custom_dir = _effective_custom_dir(api)
    if custom_dir != library.CUSTOM_DIR and custom_dir not in extra_dirs:
        extra_dirs.insert(0, custom_dir)
    try:
        label = args.label if args.label is not None else _selection(api)[0]["label"]
        report = check(args.entry, Path(args.output) if args.output else None, label=label,
                       dirs=extra_dirs, sample_overrides=overrides)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    text = [f"{'OK' if report['ok'] else '有问题'}  {report['path']}"]
    text += [f"  问题: {p}" for p in report["problems"]]
    text += [f"  提示: {w}" for w in report["warnings"]]
    text += [f"  控制台: {c}" for c in report["console"]]
    if report["png"]:
        text.append(f"  截图: {report['png']}")
    _out(args, report, "\n".join(text))
    if not report["ok"]:
        raise SystemExit(EXIT_ERROR)


def _custom_paths(extra_dirs: list[str], custom_dir: Path | None = None) -> dict:
    return {
        "root": str(library.ROOT),
        "custom_dir": str(custom_dir or library.CUSTOM_DIR),
        "bundled_plugins": str(library.ROOT / "bundled-plugins"),
        "plugins": str(library.default_config().parent / "plugins"),
        "neos_dir": str(library.ROOT / "design" / "neos"),
        "widgets_dir": str(library.ROOT / "design" / "widgets"),
        "official_dir": str(library.ROOT / "design" / "official" / "jpg"),
        "extra_dirs": extra_dirs,
        "data_dir": str(data_dir()),
    }


def cmd_custom_dir(args: argparse.Namespace) -> None:
    api = _client(required=False)
    extra_dirs = _extra_dirs(api)
    info = _custom_paths(extra_dirs, _effective_custom_dir(api))
    text = "\n".join(f"{k:14} {json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v}"
                     for k, v in info.items())
    _out(args, info, text)


def cmd_custom_list(args: argparse.Namespace) -> None:
    api = _client(required=False)
    extra_dirs = _extra_dirs(api)
    custom_dir = _effective_custom_dir(api)
    items = api.get("/api/widgets") if api is not None else catalog.widgets([Path(d) for d in extra_dirs])
    custom = [w for w in items if w["group"] in ("custom", "extra")]
    data = {"custom_dir": str(custom_dir), "extra_dirs": extra_dirs, "pages": custom}
    if custom:
        text = "\n".join(f"{w['name']:20} {w['title']}  [{w['group']}]  {w['path']}" for w in custom)
    else:
        text = f"还没有自定义页面（目录：{custom_dir}）"
    _out(args, data, text)


def cmd_custom_delete(args: argparse.Namespace) -> None:
    from .check import delete_page
    api = _client(required=False)
    pages = _selection(api)
    entries = [p["entry"] for p in pages]
    stem = args.name[:-5] if args.name.endswith(".html") else args.name
    in_cycle = [i for i, e in enumerate(entries) if catalog.split(e)[0] == stem]
    if in_cycle and not args.force:
        labels = ", ".join(pages[i]["label"] for i in in_cycle)
        raise CliError(f"{stem!r} is currently in the knob cycle ({labels}); remove it from pages first or pass --force",
                       EXIT_USAGE)
    remaining = [e for i, e in enumerate(entries) if i not in in_cycle]
    if in_cycle and not remaining:
        raise CliError(f"{stem!r} is the only page in the knob cycle; add another page before deleting it", EXIT_USAGE)
    try:
        removed_path = delete_page(stem, folder=_effective_custom_dir(api))
    except ValueError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    if in_cycle:
        _save(api, remaining)
    data = {"deleted": str(removed_path), "removed_from_cycle": len(in_cycle)}
    _out(args, data, f"已删除 {removed_path}")


def cmd_custom_dirs(args: argparse.Namespace) -> None:
    api = _client(required=False)
    settings_dict = api.get("/api/settings") if api is not None else Settings.load().to_dict()
    dirs = list(settings_dict.get("extra_dirs") or [])
    if args.action == "show":
        _out(args, {"extra_dirs": dirs}, "\n".join(dirs) if dirs else "（无额外页面目录）")
        return
    if not args.path:
        raise CliError(f"custom dirs {args.action} PATH", EXIT_USAGE)
    target = str(Path(args.path).expanduser().resolve())
    if args.action == "add":
        if not Path(target).is_dir():
            raise CliError(f"folder does not exist: {target}", EXIT_USAGE)
        if target not in dirs:
            dirs.append(target)
    elif args.action == "remove":
        matches = [d for d in dirs if str(Path(d).expanduser().resolve()) != target and d != args.path]
        if len(matches) == len(dirs):
            raise CliError(f"folder not in extra_dirs: {args.path}", EXIT_USAGE)
        dirs = matches
    if api is not None:
        updated = api.put("/api/settings", {"extra_dirs": dirs})
    else:
        current = Settings.load().update({"extra_dirs": dirs})
        current.save()
        updated = current.to_dict()
    _out(args, {"extra_dirs": updated["extra_dirs"]},
         "\n".join(updated["extra_dirs"]) if updated["extra_dirs"] else "（无额外页面目录）")


# --- keyboard (VIA / Vial) -------------------------------------------------------------------------------

_SYSTEM_ALIASES: dict[str, int] = {
    "os": 5, "system": 5, "系统": 5,
    "interval": 1, "response": 1, "按键响应间隔": 1,
    "debounce": 2, "防抖": 2, "防抖方式": 2,
    "sleep": 7, "休眠": 7, "休眠时间": 7,
    "wake": 9, "sensor": 9, "感应唤醒": 9,
    "sync": 4, "olrgb": 4, "电脑灯光同步": 4,
}


def _parse_json_or_file(spec: str) -> object:
    text = Path(spec[1:]).read_text(encoding="utf-8") if spec.startswith("@") else spec
    try:
        return json.loads(text)
    except ValueError as exc:
        raise CliError(f"invalid JSON: {exc}", EXIT_USAGE) from exc


def _parse_keycode(spec: str) -> int:
    try:
        return keycodes.parse(spec)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc


def cmd_kb_status(args: argparse.Namespace) -> None:
    api = _client()
    state = api.get("/api/keyboard/via")
    bat = state.get("battery")
    bat_s = f"{bat['percent']}%{'（充电中）' if bat.get('charging') else ''}" if bat else "未知"
    light = state.get("lighting") or {}
    eff_name = via.EFFECTS.get(light.get("effect"), str(light.get("effect")))
    lines = [
        f"连接     {state.get('connection')}{'（模拟键盘）' if state.get('simulated') else ''}  "
        f"VIA v{state.get('protocol')}  {state.get('layers')} 层  {state.get('rows')}×{state.get('cols')}",
        f"电量     {bat_s}",
        f"灯光     {eff_name}  亮度 {light.get('brightness')}  速度 {light.get('speed')}  "
        f"色相 {light.get('hue')}  饱和度 {light.get('saturation')}",
        f"备份     {'有 (' + str(state.get('backup_time') or '') + ')' if state.get('backup') else '无'}",
    ]
    _out(args, state, "\n".join(lines))


def cmd_kb_catalog(args: argparse.Namespace) -> None:
    api = _client()
    cat = api.get("/api/keyboard/via/catalog")
    if args.section:
        cat = {args.section: cat[args.section]}
    if args.search:
        q = args.search.lower()
        filtered: dict = {}
        if "keycodes" in cat:
            groups = []
            for g in cat["keycodes"]:
                hits = [k for k in g["keys"] if q in k["label"].lower() or q in k["name"].lower()
                        or q in f"0x{k['code']:04x}"]
                if hits:
                    groups.append({"group": g["group"], "keys": hits})
            filtered["keycodes"] = groups
        if "effects" in cat:
            filtered["effects"] = [e for e in cat["effects"] if q in e["name"].lower() or q == str(e["id"])]
        if "system" in cat:
            filtered["system"] = [s for s in cat["system"] if q in s["label"].lower() or q == str(s["item"])]
        if "knobs" in cat:
            filtered["knobs"] = cat["knobs"]
        cat = filtered
    lines = []
    for g in cat.get("keycodes", []):
        lines.append(f"[{g['group']}] " + ", ".join(f"{k['label']}=0x{k['code']:04X}" for k in g["keys"][:12])
                     + (f" …({len(g['keys'])})" if len(g["keys"]) > 12 else ""))
    if "effects" in cat:
        lines.append("灯效: " + ", ".join(f"{e['id']}:{e['name']}" for e in cat["effects"]))
    if "system" in cat:
        for s in cat["system"]:
            opts = ", ".join(f"{o['value']}:{o['label']}" for o in s["options"][:8])
            lines.append(f"系统项 {s['item']} ({s['label']}): {opts}{' …' if len(s['options']) > 8 else ''}")
    _out(args, cat, "\n".join(lines))


def cmd_kb_battery(args: argparse.Namespace) -> None:
    api = _client()
    data = api.get("/api/keyboard/via/battery")
    bat = data.get("battery")
    text = f"{bat['percent']}%{'（充电中）' if bat.get('charging') else ''}" if bat else "未读取到电量"
    _out(args, data, text)


def cmd_kb_key(args: argparse.Namespace) -> None:
    api = _client()
    code = _parse_keycode(args.keycode)
    res = api.put("/api/keyboard/via/key", {"layer": args.layer, "row": args.row, "col": args.col, "keycode": code})
    _out(args, res, f"层 {args.layer} ({args.row},{args.col}) = {res['label']} (0x{res['code']:04X})")


def cmd_kb_knob(args: argparse.Namespace) -> None:
    api = _client()
    enc_map = {"volume": 0, "0": 0, "screen": 1, "1": 1}
    if args.encoder not in enc_map:
        raise CliError("knob must be screen|volume (or 1|0)", EXIT_USAGE)
    code = _parse_keycode(args.keycode)
    res = api.put("/api/keyboard/via/knob", {"layer": args.layer, "encoder": enc_map[args.encoder],
                                             "gesture": args.gesture, "keycode": code})
    _out(args, res, f"层 {args.layer} {args.encoder}.{args.gesture} = {res['label']} (0x{res['code']:04X})")


def cmd_kb_lighting(args: argparse.Namespace) -> None:
    api = _client()
    if not args.pairs:
        light = api.get("/api/keyboard/via")["lighting"]
        out = {**light, "effect_name": via.EFFECTS.get(light.get("effect"), "")}
        _out(args, out, f"{out['effect_name']} (effect={light['effect']})  亮度={light['brightness']}  "
                        f"速度={light['speed']}  色相={light['hue']}  饱和度={light['saturation']}")
        return
    changes: dict[str, int] = {}
    effect_by_name = {v.lower(): k for k, v in via.EFFECTS.items()}
    for pair in args.pairs:
        k, sep, v = pair.partition("=")
        if not sep or k not in ("brightness", "effect", "speed", "hue", "saturation"):
            raise CliError(f"{pair!r}: use brightness|effect|speed|hue|saturation=VALUE", EXIT_USAGE)
        if k == "effect" and not v.isdigit():
            if v.lower() not in effect_by_name:
                raise CliError(f"unknown lighting effect {v!r}; run `kb catalog --section effects`", EXIT_USAGE)
            changes[k] = effect_by_name[v.lower()]
        else:
            try:
                changes[k] = int(v)
            except ValueError as exc:
                raise CliError(f"{pair!r}: value must be an integer", EXIT_USAGE) from exc
    res = api.put("/api/keyboard/via/lighting", changes)
    out = {**res, "effect_name": via.EFFECTS.get(res.get("effect"), "")}
    _out(args, out, f"灯光已保存：{out['effect_name']}  亮度={res['brightness']}  速度={res['speed']}")


def cmd_kb_system(args: argparse.Namespace) -> None:
    api = _client()
    if not args.item:
        state = api.get("/api/keyboard/via")
        sys_vals = state.get("system") or {}
        items = []
        lines = []
        for item_id, (label, opts) in via.SYSTEM_ITEMS.items():
            val = sys_vals.get(str(item_id), sys_vals.get(item_id))
            val_label = opts.get(val, str(val)) if val is not None else "—"
            items.append({"item": item_id, "label": label, "value": val, "value_label": val_label})
            lines.append(f"  {item_id:2d}  {label:8} = {val} ({val_label})")
        _out(args, items, "键盘系统设置:\n" + "\n".join(lines))
        return
    if args.value is None:
        raise CliError("kb system ITEM VALUE", EXIT_USAGE)
    raw_item = args.item.strip().lower()
    if raw_item.isdigit():
        item_id = int(raw_item)
    elif raw_item in _SYSTEM_ALIASES:
        item_id = _SYSTEM_ALIASES[raw_item]
    else:
        raise CliError(f"unknown system item {args.item!r}; valid IDs: {sorted(via.SYSTEM_ITEMS)} "
                       f"or aliases: {', '.join(('os', 'interval', 'debounce', 'sleep', 'wake', 'sync'))}", EXIT_USAGE)
    res = api.put("/api/keyboard/via/system", {"item": item_id, "value": args.value})
    label = via.SYSTEM_ITEMS.get(item_id, (str(item_id), {}))[0]
    _out(args, {"item": item_id, "label": label, **res}, f"{label} ({item_id}) = {res['value']}")


def cmd_kb_macros(args: argparse.Namespace) -> None:
    api = _client()
    if args.action == "show":
        state = api.get("/api/keyboard/via")
        data = {"macros": state.get("macros"), "macro_space": state.get("macro_space"),
                "labels": (state.get("labels") or {}).get("macros", {})}
        macros = data["macros"] or []
        lines = [f"宏空间: {data['macro_space']}" if data["macro_space"] else "宏: 不支持"]
        for i, m in enumerate(macros):
            lbl = data["labels"].get(str(i), "")
            if m or lbl:
                lines.append(f"  M{i + 1} (index {i}){' · ' + lbl if lbl else ''}: {json.dumps(m, ensure_ascii=False)}")
        _out(args, data, "\n".join(lines))
        return
    if args.action == "set-all":
        if not args.items:
            raise CliError("kb macros set-all JSON_OR_@FILE", EXIT_USAGE)
        payload = _parse_json_or_file(args.items[0])
        if not isinstance(payload, list):
            raise CliError("macros payload must be a JSON list of macro action lists", EXIT_USAGE)
        res = api.put("/api/keyboard/via/macros", {"macros": payload})
        _out(args, res, f"宏已写入（已用 {res['macro_space']['used']}/{res['macro_space']['size']} 字节）")
        return
    if not args.items or not args.items[0].isdigit():
        raise CliError(f"kb macros {args.action} INDEX" + (" ACTIONS_JSON_OR_@FILE" if args.action == "set" else ""),
                       EXIT_USAGE)
    index = int(args.items[0])
    state = api.get("/api/keyboard/via")
    macros = state.get("macros")
    if macros is None:
        raise CliError("keyboard does not report macros", EXIT_ERROR)
    if not 0 <= index < len(macros):
        raise CliError(f"macro index out of range (0..{len(macros) - 1})", EXIT_USAGE)
    if args.action == "clear":
        macros[index] = []
    elif args.action == "set":
        if len(args.items) < 2:
            raise CliError("kb macros set INDEX ACTIONS_JSON_OR_@FILE", EXIT_USAGE)
        actions = _parse_json_or_file(args.items[1])
        if not isinstance(actions, list):
            raise CliError("macro actions must be a JSON list", EXIT_USAGE)
        macros[index] = actions
    res = api.put("/api/keyboard/via/macros", {"macros": macros})
    _out(args, res, f"M{index + 1} 已保存（已用 {res['macro_space']['used']}/{res['macro_space']['size']} 字节）")


def cmd_kb_tapdance(args: argparse.Namespace) -> None:
    api = _client()
    if args.action == "show":
        state = api.get("/api/keyboard/via")
        tds = state.get("tap_dances") or []
        labels = (state.get("labels") or {}).get("tap_dances", {})
        data = {"tap_dances": tds, "labels": labels,
                "names": {str(c): keycodes.describe(c) for td in tds for f in via.TD_FIELDS for c in (td[f],)}}
        lines = []
        for td in tds:
            i = td["index"]
            lbl = labels.get(str(i), "")
            parts = "  ".join(f"{f}={keycodes.describe(td[f])['label'] or '无'}" for f in via.TD_FIELDS)
            lines.append(f"  TD{i + 1} (index {i}){' · ' + lbl if lbl else ''}: {parts}  term={td['term']}ms")
        _out(args, data, "\n".join(lines) if lines else "不支持高级键（Tap Dance）")
        return
    if not args.items or not args.items[0].isdigit():
        raise CliError(f"kb tapdance {args.action} INDEX [tap=.. hold=.. double_tap=.. tap_hold=.. term=..]", EXIT_USAGE)
    index = int(args.items[0])
    if args.action == "clear":
        payload = {"index": index, "tap": 0, "hold": 0, "double_tap": 0, "tap_hold": 0, "term": 200}
    else:
        state = api.get("/api/keyboard/via")
        tds = state.get("tap_dances") or []
        existing = next((t for t in tds if t["index"] == index),
                        {"tap": 0, "hold": 0, "double_tap": 0, "tap_hold": 0, "term": 200})
        payload = {"index": index, **{f: existing[f] for f in via.TD_FIELDS}, "term": existing["term"]}
        if len(args.items) < 2:
            raise CliError("kb tapdance set INDEX tap=..|hold=..|double_tap=..|tap_hold=..|term=..", EXIT_USAGE)
        for pair in args.items[1:]:
            k, sep, v = pair.partition("=")
            if not sep or k not in (*via.TD_FIELDS, "term"):
                raise CliError(f"{pair!r}: use tap|hold|double_tap|tap_hold|term=VALUE", EXIT_USAGE)
            if k == "term":
                try:
                    payload["term"] = int(v)
                except ValueError as exc:
                    raise CliError(f"term must be an integer ms: {v!r}", EXIT_USAGE) from exc
            else:
                payload[k] = _parse_keycode(v)
    res = api.put("/api/keyboard/via/tapdance", payload)
    _out(args, res, f"TD{index + 1} 已写入键盘（term={res['term']}ms）")


def cmd_kb_label(args: argparse.Namespace) -> None:
    api = _client()
    res = api.put("/api/keyboard/via/label", {"kind": args.kind, "index": args.index, "name": args.name or ""})
    _out(args, res, f"已更新 {args.kind}[{args.index}] 标签")


def cmd_kb_preset(args: argparse.Namespace) -> None:
    api = _client()
    if args.action == "status":
        res = api.get("/api/keyboard/via/screen-preset")
    elif args.action == "apply":
        res = api.post("/api/keyboard/via/screen-preset/apply", {"force": bool(args.force)})
    else:
        res = api.post("/api/keyboard/via/screen-preset/restore", {"force": bool(args.force)})
    state_labels = {"applied": "已填入", "available": "空闲可填", "custom": "已自定义"}
    lines = [f"Fn 屏幕控制预设：{res.get('status')}（已填 {res.get('applied_count', 0)} / 可填 {res.get('available_count', 0)} / 已自定义 {res.get('custom_count', 0)}）"]
    for slot in res.get("slots") or ():
        cur = (slot.get("current_desc") or {}).get("label") or "—"
        tgt = (slot.get("target_desc") or {}).get("name") or slot.get("action") or ""
        st = state_labels.get(slot.get("state", ""), slot.get("state", ""))
        lines.append(f"  {slot['combo']:<14} [{st}]  当前={cur}  预设={tgt}")
    _out(args, res, "\n".join(lines))


def cmd_kb_restore(args: argparse.Namespace) -> None:
    api = _client()
    res = api.post("/api/keyboard/via/restore")
    _out(args, res, f"已恢复键盘备份（变更 {res['changed']} 项）")


# --- parser ----------------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("--json", action="store_true", dest="root_json", default=False,
                             help="machine-readable output")
    group_common = argparse.ArgumentParser(add_help=False)
    group_common.add_argument("--json", action="store_true", dest="group_json", default=False,
                              help="machine-readable output")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", dest="sub_json", default=False,
                        help="machine-readable output")
    parser = argparse.ArgumentParser(prog="screenctl", parents=[root_common],
                                     description="Control the Neos75 screen service (neos75d)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:  # noqa: ANN001
        cmd = sub.add_parser(name, help=help_text, parents=[common])
        cmd.set_defaults(func=func)
        return cmd

    add("status", cmd_status, "service, device, keyboard, runner, pages and paths")
    w = add("widgets", cmd_widgets, "the page library (every widget that can be a page)")
    w.add_argument("--group", choices=["neos", "custom", "classic", "extra"])
    w.add_argument("--category", choices=[k for k, _ in catalog.CATEGORIES],
                   help="filter by functional category")
    w.add_argument("--search", help="filter by name, title, category or description")
    p = add("pages", cmd_pages, "show or change the knob pages: show | set A B C | add E [--at 9] | remove 9 | "
                                "move 9 7 | replace 9 E | options 9 key=value")
    p.add_argument("action", nargs="?", default="show",
                   choices=["show", "set", "add", "remove", "move", "replace", "options"])
    p.add_argument("items", nargs="*")
    p.add_argument("--at", help="add: insert at this page (e.g. 7); default: at the end")
    pv = add("preview", cmd_preview, "render a page to PNG (sample data)")
    pv.add_argument("entry", help="widget name with optional ?options, or a path to an .html file")
    pv.add_argument("-o", "--output")
    pv.add_argument("--label")
    pv.add_argument("--width", type=int, default=480)
    pv.add_argument("--fresh", action="store_true", help="ignore the cache")
    pv.add_argument("--offline", action="store_true", help="render in this process, not in the service")
    sc = add("screenshot", cmd_screenshot, "the frame the screen shows now (JPEG)")
    sc.add_argument("-o", "--output")
    p5 = add("page5", cmd_page5,
             "save an image, animated image (GIF/WebP/APNG) or short video persistently to stock Page 5")
    p5.add_argument("file", help="path to image / animated image / video file")
    p5.add_argument("--fit", default="cover", choices=["cover", "contain", "stretch"])
    p5.add_argument("--quality", type=int, default=85, help="JPEG quality 30..95 (auto-steps down if needed)")
    p5.add_argument("--max-frames", type=int, default=256, help="max animation frames 2..256")
    p5.add_argument("--speed", type=float, default=1.0, help="playback speed multiplier (e.g. 0.5, 1, 1.5, 2)")
    p5.add_argument("--fps", type=float, help="max frame rate (default auto / 15 fps for videos)")
    p5.add_argument("--start", type=float, default=0.0, help="video start offset in seconds")
    p5.add_argument("--duration", type=float, default=15.0, help="max video clip duration in seconds")
    for name, text in (("start", "start the widget runner"), ("stop", "stop it (releases the device)"),
                       ("restart", "restart it")):
        add(name, cmd_runner, text)
    add("shutdown", cmd_shutdown, "stop the runner and shut down the neos75d service")
    st = add("settings", cmd_settings, "show or change settings: key=value (JSON values)")
    st.add_argument("pairs", nargs="*")
    ev = add("events", cmd_events, "stream events as JSON lines (page, knob, visibility, keyboard, tick, ...)")
    ev.add_argument("--type", help="comma-separated event types")
    ev.add_argument("--count", type=int, help="stop after this many events")
    kn = add("knob", cmd_knob, "turn the screen knob one step (next/prev; press: fake device only)")
    kn.add_argument("direction", choices=["next", "prev", "press"])
    ko = add("knobs", cmd_knobs, "what the two knobs do: show | set screen.cw scroll_down | set volume.press keys "
                                 "ctrl+z | set screen.hold_cw run C:/app.exe | reset [screen.cw] | on | off")
    ko.add_argument("action", nargs="?", default="show", choices=["show", "set", "reset", "on", "off"])
    ko.add_argument("items", nargs="*")
    md = sub.add_parser("media", parents=[group_common],
                        help="macOS 可选系统媒体信息：status | install | uninstall（读取所有播放器）")
    md_sub = md.add_subparsers(dest="media_cmd", required=True)
    md_status = md_sub.add_parser("status", parents=[common], help="是否已启用系统媒体信息")
    md_status.set_defaults(func=cmd_media, media_action="status")
    md_install = md_sub.add_parser("install", parents=[common],
                                   help="安装随包的系统媒体组件并自检（启用后无需按播放器授权）")
    md_install.add_argument("--source", help="从该目录安装（默认使用随包的 media-remote）")
    md_install.set_defaults(func=cmd_media, media_action="install")
    md_remove = md_sub.add_parser("uninstall", parents=[common],
                                  help="卸载系统媒体信息，回退 Apple Music / Spotify")
    md_remove.set_defaults(func=cmd_media, media_action="uninstall")
    lg = add("log", cmd_log, "recent service log")
    lg.add_argument("--lines", type=int, default=40)

    def add_group(name: str, dest: str, help_text: str):  # noqa: ANN202
        grp = sub.add_parser(name, help=help_text, parents=[group_common])
        return grp.add_subparsers(dest=dest, required=True)

    def add_sub(parent_sub, name: str, func, help_text: str, *, with_common: bool = True) -> argparse.ArgumentParser:  # noqa: ANN001
        cmd = parent_sub.add_parser(name, help=help_text, parents=[common] if with_common else [])
        cmd.set_defaults(func=func)
        return cmd

    pg = add_group("plugin", "plugin_cmd", "create, validate and manage page plugins")
    add_sub(pg, "list", cmd_plugin, "list installed plugins, grants and runtime health")
    for op in ("new", "check", "install"):
        plugin_parser = add_sub(pg, op, cmd_plugin, op + " a plugin directory (installation does not grant execution)")
        plugin_parser.add_argument("folder")
        if op == "new":
            plugin_parser.add_argument("--template", choices=("page", "provider", "bundle"), action="append",
                                       help="可重复选择 page 和 provider，默认同时生成两者（bundle）")
    for op in ("dependencies", "logs"):
        add_sub(pg, op, cmd_plugin, "inspect plugin " + op).add_argument("id")
    for op in ("start", "restart", "stop", "revoke", "remove"):
        add_sub(pg, op, cmd_plugin, op + " an installed plugin").add_argument("id")

    fd_sub = add_group("feed", "feed_cmd", "inspect, push or clear widget data feeds (agent*, custom:<slug>, status*)")
    add_sub(fd_sub, "list", cmd_feed_list, "list active system, provider and external feed channels")
    fd_push = add_sub(fd_sub, "push", cmd_feed_push, "push an update to an external feed channel (agent*, custom:<slug>, status*)", with_common=False)
    fd_push.add_argument("channel", help="channel name: agent[:slug], custom:<slug> or status[:slug]")
    fd_push.add_argument("payload", nargs="?", help="optional JSON payload or @file.json")
    fd_push.add_argument("--json", nargs="?", const=True, action="append", dest="feed_json_flags",
                         help="JSON payload/file for custom channels, or flag alone for machine-readable output")
    fd_push.add_argument("--stdin", action="store_true", help="read JSON payload from standard input")
    fd_push.add_argument("--mode", choices=["onair", "meeting", "focus", "away"], help="status lamp mode (status channel)")
    fd_push.add_argument("--sub", help="status lamp subtitle (max 80 chars, status channel)")
    fd_push.add_argument("--source", help="source label (e.g. Codex, Claude Code)")
    fd_push.add_argument("--project", help="project label")
    fd_push.add_argument("--state", choices=["running", "waiting", "done", "error", "idle", "ready", "stale"])
    fd_push.add_argument("--title", help="one-line task summary")
    fd_push.add_argument("--progress", type=float, help="progress percentage 0..100")
    fd_push.add_argument("--ttl", type=float, help="TTL in seconds (5..86400)")
    fd_push.add_argument("--quota-ttl", type=float, help="quota windows TTL in seconds (5..86400)")
    fd_push.add_argument("--window", action="append", help="quota window LABEL:USED[:RESET] (repeatable)")
    fd_push.add_argument("--replace", action="store_true", help="replace entire channel instead of preserving omitted sections")
    fd_clear = add_sub(fd_sub, "clear", cmd_feed_clear, "clear an external feed channel (or only task/quota for agent)")
    fd_clear.add_argument("channel", help="channel name: agent[:slug], custom:<slug> or status[:slug]")
    fd_clear.add_argument("--part", choices=["task", "quota"], help="clear only task or only quota windows (agent only)")

    cap_sub = add_group("capability", "capability_cmd", "discover screen contracts or configure built-in services")
    add_sub(cap_sub, "list", cmd_capability_list, "list registered capabilities and their status")
    for op in ("describe", "providers"):
        add_sub(cap_sub, op, cmd_capability_list, "inspect a versioned contract").add_argument("name")
    cap_set = add_sub(cap_sub, "set", cmd_capability_set, "update capability config: NAME key=value ...")
    cap_set.add_argument("name", help="capability name (e.g. weather, calendar, audio, lyrics, media_history, typing)")
    cap_set.add_argument("pairs", nargs="+", help="key=value settings (JSON values supported)")
    add_sub(cap_sub, "refresh", cmd_capability_refresh, "trigger an immediate refresh for a capability").add_argument("name", help="capability name")
    add_sub(cap_sub, "clear", cmd_capability_clear, "clear cached or accumulated data for a capability").add_argument("name", help="capability name")
    cap_act = add_sub(cap_sub, "action", cmd_capability_action, "invoke an action on a capability")
    cap_act.add_argument("name", help="capability name (e.g. timer, state)")
    cap_act.add_argument("action", help="action name (e.g. toggle, reset, inc, increment)")
    cap_act.add_argument("--params", help="optional JSON object or @file.json")

    scr_sub = add_group("screen", "screen_cmd", "control the active screen (actions, v5 live backlight, hardware diag)")
    scr_act = add_sub(scr_sub, "action", cmd_screen_action, "dispatch an action ID or trigger to the active page")
    scr_act.add_argument("target", help="action ID (e.g. toggle, next) or trigger (e.g. screen:primary)")
    scr_act.add_argument("--params", help="optional JSON object or @file.json")
    scr_bl = add_sub(scr_sub, "backlight", cmd_screen_backlight, "set RAM-only PWM backlight (0..100) or restore stock (auto)")
    scr_bl.add_argument("level", help="0..100 (PWM percent, zero flash writes) or auto|restore")
    add_sub(scr_sub, "diag", cmd_screen_diag, "read-only v5 hardware diagnostics (direct FB, DMA2D, flips, ring peaks)")

    wst_sub = add_group("state", "state_cmd", "inspect or update persisted page state (state:<ns>)")
    add_sub(wst_sub, "get", cmd_state_get, "read a persisted state namespace").add_argument("namespace", help="namespace slug (e.g. water)")
    for sub_name, fn, help_txt, rules_help in (
        ("set", cmd_state_set, "replace a persisted state namespace", "optional background rules JSON object (daily_reset, countdown)"),
        ("patch", cmd_state_patch, "shallow-merge fields or rules into a state namespace", "optional background rules JSON patch"),
    ):
        cmd_st = add_sub(wst_sub, sub_name, fn, help_txt)
        cmd_st.add_argument("namespace", help="namespace slug")
        cmd_st.add_argument("items", nargs="*", help="JSON object, @file.json, or key=value pairs")
        cmd_st.add_argument("--rules", help=rules_help)
        cmd_st.add_argument("--stdin", action="store_true", help="read JSON payload from stdin")
    add_sub(wst_sub, "clear", cmd_state_clear, "delete a persisted state namespace").add_argument("namespace", help="namespace slug")

    def _add_new_args(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument("name")
        cmd.add_argument("--title")
        cmd.add_argument("--description")
        cmd.add_argument("--layout", default="strip", choices=["strip", "full", "blank"],
                         help="template: strip (left Néos bar), full (stock status bar), blank (480x360 canvas)")
        cmd.add_argument("--fps", type=float, help="optional starting rate for adaptive rendering (default auto)")
        cmd.add_argument("--audio", action="store_true", help="enable live audio level/spectrum (<body data-audio>)")
        cmd.add_argument("--folder")
        cmd.add_argument("--force", action="store_true")

    nw = add("new", cmd_new, "create a new custom page from a template (design/custom/NAME.html)")
    _add_new_args(nw)
    ck = add("check", cmd_check, "load a page offline via Chrome/Edge CDP and report problems (+ PNG with -o)")
    ck.add_argument("entry")
    ck.add_argument("-o", "--output")
    ck.add_argument("--label")
    ck.add_argument("--data", help='JSON object overriding sample DATA fields (e.g. \'{"cpu":98}\')')

    cu = sub.add_parser("custom", help="manage custom screen pages (list, dir, new, delete, dirs)", parents=[group_common])
    cu_sub = cu.add_subparsers(dest="custom_cmd", required=True)
    cu_list = cu_sub.add_parser("list", help="list custom and extra-folder pages", parents=[common])
    cu_list.set_defaults(func=cmd_custom_list)
    cu_dir = cu_sub.add_parser("dir", help="show custom_dir, design folders and extra_dirs", parents=[common])
    cu_dir.set_defaults(func=cmd_custom_dir)
    cu_new = cu_sub.add_parser("new", help="create a new custom page from a template", parents=[common])
    _add_new_args(cu_new)
    cu_new.set_defaults(func=cmd_new)
    cu_del = cu_sub.add_parser("delete", help="delete a custom page HTML file from custom_dir", parents=[common])
    cu_del.add_argument("name")
    cu_del.add_argument("--force", action="store_true", help="also remove from knob cycle if currently selected")
    cu_del.set_defaults(func=cmd_custom_delete)
    cu_dirs = cu_sub.add_parser("dirs", help="show, add or remove extra custom-page folders", parents=[common])
    cu_dirs.add_argument("action", nargs="?", default="show", choices=["show", "add", "remove"])
    cu_dirs.add_argument("path", nargs="?")
    cu_dirs.set_defaults(func=cmd_custom_dirs)

    kb = sub.add_parser("kb", help="configure the keyboard itself over VIA/Vial (keys, knobs, lighting, macros, ...)",
                        parents=[group_common])
    kb.set_defaults(func=cmd_kb_status)
    kb_sub = kb.add_subparsers(dest="kb_cmd")

    def add_kb(name: str, func, help_text: str) -> argparse.ArgumentParser:  # noqa: ANN001
        cmd = kb_sub.add_parser(name, help=help_text, parents=[common])
        cmd.set_defaults(func=func)
        return cmd

    add_kb("status", cmd_kb_status, "read full keyboard state (keymap, encoders, lighting, system, macros, tap dances)")
    kc = add_kb("catalog", cmd_kb_catalog, "keycode groups, lighting effects, system items and knobs")
    kc.add_argument("--section", choices=["keycodes", "effects", "system", "knobs"])
    kc.add_argument("--search", help="filter by name, label or code")
    add_kb("battery", cmd_kb_battery, "read keyboard battery level and charging state")
    kk = add_kb("key", cmd_kb_key, "set one key: LAYER ROW COL KEYCODE (hex or name, e.g. A, Mute, Ctrl+C, M1, TD1)")
    kk.add_argument("layer", type=int)
    kk.add_argument("row", type=int)
    kk.add_argument("col", type=int)
    kk.add_argument("keycode")
    kkn = add_kb("knob", cmd_kb_knob, "set firmware knob mapping: LAYER screen|volume cw|ccw|press KEYCODE")
    kkn.add_argument("layer", type=int)
    kkn.add_argument("encoder", choices=["screen", "volume", "0", "1"])
    kkn.add_argument("gesture", choices=["cw", "ccw", "press"])
    kkn.add_argument("keycode")
    kl = add_kb("lighting", cmd_kb_lighting, "show or set RGB lighting: brightness= effect= speed= hue= saturation=")
    kl.add_argument("pairs", nargs="*")
    ks = add_kb("system", cmd_kb_system, "show or set keyboard system item: [ITEM VALUE] (e.g. sleep 15, os 0)")
    ks.add_argument("item", nargs="?")
    ks.add_argument("value", nargs="?", type=int)
    km = add_kb("macros", cmd_kb_macros, "show | set INDEX ACTIONS_JSON | clear INDEX | set-all JSON_OR_@FILE")
    km.add_argument("action", nargs="?", default="show", choices=["show", "set", "clear", "set-all"])
    km.add_argument("items", nargs="*")
    kt = add_kb("tapdance", cmd_kb_tapdance, "show | set INDEX tap=.. hold=.. double_tap=.. tap_hold=.. term=.. | clear INDEX")
    kt.add_argument("action", nargs="?", default="show", choices=["show", "set", "clear"])
    kt.add_argument("items", nargs="*")
    klb = add_kb("label", cmd_kb_label, "set or clear local display name for a macro or tap dance")
    klb.add_argument("kind", choices=["macros", "tap_dances"])
    klb.add_argument("index", type=int)
    klb.add_argument("name", nargs="?", default="")
    kp = add_kb("preset", cmd_kb_preset, "manage reversible Fn-layer screen control preset: status | apply | restore")
    kp.add_argument("action", nargs="?", default="status", choices=["status", "apply", "restore"])
    kp.add_argument("--force", action="store_true", help="also overwrite/restore slots modified manually")
    add_kb("restore", cmd_kb_restore, "restore the keyboard from its automatic backup")
    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(argv)
    feed_json_flags = getattr(args, "feed_json_flags", None) or ()
    args.json = bool(
        getattr(args, "root_json", False)
        or getattr(args, "group_json", False)
        or getattr(args, "sub_json", False)
        or any(item is True for item in feed_json_flags)
    )
    try:
        args.func(args)
    except CliError as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except ApiFailure as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "status": exc.status}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "code": EXIT_USAGE}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:
        return int(exc.code or 0)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
