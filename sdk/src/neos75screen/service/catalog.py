"""The page library as clients see it: every widget with a title, a description, its group and the options
it takes (`?key=value` in a selection entry).

A page describes itself with meta tags in its <head> (the skill teaches agents to add them):

    <meta name="neos75:title" content="天气">
    <meta name="neos75:description" content="今天的天气和气温">
    <meta name="neos75:category" content="clock">
    <meta name="neos75:options" content='[{"key": "city", "type": "text", "label": "城市", "default": "上海"}]'>

Option types: `text`, `number`, `file` (a local file path; `accept` lists extensions), `select` (`choices`:
[[value, label], ...]), `bool` (`on` / `off`: the values written for checked / unchecked; "" leaves the key
out). Pages written before these tags get their description from `BUILTIN` below.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from ..live import library
from ..live.actions import normalize_page_actions
from ..live.pacing import MAX_FPS, page_rates

_PHOTO_EXT = ["jpg", "jpeg", "png", "webp", "gif", "svg", "bmp"]
_MEDIA_EXT = ["gif", "webp", "apng", "png", "mp4", "webm", "mov", "m4v", "mkv", "avi", "ogv", "jpg", "jpeg", "bmp", "svg"]

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("music", "音乐音频"),
    ("clock", "时钟天气"),
    ("system", "系统与键盘"),
    ("focus", "效率状态"),
    ("media", "图片视频"),
    ("custom", "我的页面"),
)
CATEGORY_LABELS: dict[str, str] = dict(CATEGORIES)
CATEGORY_ORDER: dict[str, int] = {key: i for i, (key, _) in enumerate(CATEGORIES)}

# Built-in functional category and curated display order within each category.
# Classic pages share functional categories and are ordered after Néos pages.
BUILTIN_CATEGORY: dict[str, tuple[str, int]] = {
    # 音乐音频
    "neos_player": ("music", 10),
    "neos_hifi_player": ("music", 20),
    "neos_cassette": ("music", 30),
    "neos_cover": ("music", 40),
    "neos_lyrics": ("music", 50),
    "neos_vu": ("music", 60),
    "neos_radio": ("music", 70),
    "hifi_player": ("music", 110),
    "retro_player": ("music", 120),
    # 时钟天气
    "neos_clock": ("clock", 10),
    "neos_hifi_clock": ("clock", 20),
    "neos_nixie": ("clock", 30),
    "neos_worldclock": ("clock", 40),
    "neos_weather": ("clock", 50),
    "hifi_clock": ("clock", 110),
    "retro_clock": ("clock", 120),
    # 系统与键盘
    "neos_system": ("system", 10),
    "neos_hifi_meters": ("system", 20),
    "neos_network": ("system", 30),
    "neos_keymap": ("system", 40),
    "neos_typing": ("system", 50),
    "hifi_system": ("system", 110),
    # 效率状态
    "neos_pomodoro": ("focus", 10),
    "neos_calendar": ("focus", 20),
    "neos_meeting": ("focus", 30),
    "neos_onair": ("focus", 40),
    "neos_agent": ("focus", 50),
    # 图片视频
    "neos_media": ("media", 10),
    "neos_photo": ("media", 20),
    "neos_pip": ("media", 25),
    "neos_aquarium": ("media", 30),
    "neos_rain": ("media", 40),
}

_CREDIT_MSH: dict[str, str] = {"label": "原版视觉", "text": "致谢设计师 MSH"}
_CREDIT_COOLMANMAN: dict[str, str] = {"label": "灵感来源", "text": "致谢社区用户 coolmanman"}
_CREDIT_CASSETTE: dict[str, str] = {
    "label": "作品改编",
    "text": "Tom Hazledine《CSS Cassette》（CodePen · MIT）",
    "url": "https://codepen.io/tomhazledine/pen/RwxeVw",
}
_CREDIT_HIFI_CLOCK: dict[str, str] = {
    "label": "作品改编",
    "text": "Paul Noble《CSS Clock》（CodePen · MIT）",
    "url": "https://codepen.io/paulnoble/pen/gbPGMZZ",
}
_CREDIT_HIFI_SYSTEM: dict[str, str] = {
    "label": "作品改编",
    "text": "J Lopes《Skeuomorphic boombox》（CodePen · MIT）",
    "url": "https://codepen.io/offeringofpie/pen/ogveLjq",
}
_CREDIT_NIXIE: dict[str, str] = {
    "label": "作品改编",
    "text": "K Rajtilak《nixie-tube-clock》（GitHub · MIT）",
    "url": "https://github.com/rajtilak-2020/nixie-tube-clock",
}
_CREDIT_WEBAMP: dict[str, str] = {
    "label": "开源项目",
    "text": "Jordan Eldredge 等《Webamp》（GitHub · MIT）",
    "url": "https://github.com/captbaritone/webamp",
}


def _editor_options(editor: str) -> list[dict]:
    """Default form for the standard crop editor, unless the page supplies its own."""
    if editor not in ("image", "media"):
        return []
    options = [
        {"key": "src", "type": "file", "label": "图片" if editor == "image" else "图片 / 动图 / 视频",
         "accept": _PHOTO_EXT if editor == "image" else _MEDIA_EXT},
        {"key": "full", "type": "bool", "label": "全屏（不显示左侧装饰条）", "on": "1", "off": "", "default": False},
        {"key": "fit", "type": "select", "label": "缩放", "default": "cover",
         "choices": [["cover", "填满裁切"], ["contain", "完整显示"]]},
    ]
    if editor == "media":
        options.extend([
            {"key": "speed", "type": "select", "label": "播放倍速", "default": "1",
             "choices": [["0.5", "0.5×"], ["1", "1×"], ["1.5", "1.5×"], ["2", "2×"]]},
            {"key": "fps", "type": "select", "label": "帧率上限", "default": "20",
             "choices": [["10", "10 fps"], ["15", "15 fps"], ["20", "20 fps"], ["30", "30 fps"]]},
        ])
    options.append({"key": "pill", "type": "bool", "label": "显示页码", "on": "", "off": "0", "default": True})
    return options


BUILTIN: dict[str, dict] = {
    "neos_clock": {
        "title": "时钟",
        "description": "星期、日期、周数，下方大字时间（原厂 Page 3 计时器底图）",
        "credits": [_CREDIT_MSH],
    },
    "neos_system": {
        "title": "系统监控",
        "description": "CPU、GPU、内存、GPU 温度、磁盘与下载速度（原厂 Page 1 底图）",
        "credits": [_CREDIT_MSH],
    },
    "neos_player": {
        "title": "正在播放",
        "description": "保留键盘状态栏，显示曲目信息、旋转的黑胶和播放进度",
        "credits": [_CREDIT_MSH],
        "options": [
            {"key": "cover", "type": "select", "label": "封面样式", "quick": True, "default": "vinyl",
             "choices": [["vinyl", "半出黑胶"], ["card", "精装方封"], ["off", "原版"]]},
        ],
    },
    "neos_hifi_clock": {
        "title": "Hi-Fi 表盘",
        "description": "镀铬表圈指针时钟，红色秒针与日期窗",
        "credits": [
            _CREDIT_MSH,
            {"label": "表盘改编", "text": _CREDIT_HIFI_CLOCK["text"], "url": _CREDIT_HIFI_CLOCK["url"]},
        ],
    },
    "neos_hifi_meters": {
        "title": "Hi-Fi 电平表",
        "description": "CPU/GPU 指针 VU 表，内存、温度、磁盘、网络推子",
        "credits": [
            _CREDIT_MSH,
            {"label": "仪表改编", "text": _CREDIT_HIFI_SYSTEM["text"], "url": _CREDIT_HIFI_SYSTEM["url"]},
        ],
    },
    "neos_hifi_player": {
        "title": "Hi-Fi 播放器",
        "description": "专辑封面、曲目信息与 24 段实时频谱",
        "credits": [_CREDIT_MSH],
        "options": [
            {"key": "cover", "type": "bool", "label": "显示封面", "quick": True, "on": "", "off": "0", "default": True},
        ],
        "variants": [
            {"label": "显示封面", "options": {"cover": ""}},
            {"label": "原版", "options": {"cover": "0"}},
        ],
    },
    "neos_nixie": {
        "title": "数码管时钟",
        "description": "玻璃舱里的段码时钟，银蓝色辉光",
        "credits": [
            _CREDIT_MSH,
            {"label": "辉光管改编", "text": _CREDIT_NIXIE["text"], "url": _CREDIT_NIXIE["url"]},
        ],
    },
    "neos_cover": {
        "title": "沉浸封面",
        "description": "选择封面流、大封套或黑胶唱盘，背景随专辑变色。",
        "credits": [{"label": "灵感来源", "text": "封面流样式致谢社区用户 coolmanman"}],
        "options": [
            {"key": "style", "type": "select", "label": "唱机样式", "quick": True, "default": "coverflow",
             "choices": [["coverflow", "封面流"], ["stage", "大封套"], ["platter", "黑胶唱盘"]]},
        ],
    },
    "neos_photo": {
        "title": "图片", "description": "你的图片，像原厂自定义图片页；可选全屏",
        "credits": [_CREDIT_MSH],
    },
    "neos_media": {
        "title": "图片 / 动图 / 视频",
        "description": "支持静图、GIF / WebP / APNG 动图与 MP4 / WebM / MOV 短视频；本地素材内存直推流畅播放，也可一键持久存入键盘 Page 5 离线显示",
        "credits": [_CREDIT_MSH],
    },
    "hifi_clock": {"title": "经典 · Hi-Fi 时钟", "description": "Braun 风格表盘", "credits": [_CREDIT_HIFI_CLOCK]},
    "hifi_system": {"title": "经典 · Hi-Fi 系统", "description": "VU 表与推子", "credits": [_CREDIT_HIFI_SYSTEM]},
    "hifi_player": {"title": "经典 · Webamp", "description": "Webamp 播放器与皮肤", "credits": [_CREDIT_WEBAMP],
                    "options": [{"key": "skin", "type": "text", "label": "皮肤（.wsz 路径或 URL）"}]},
    "retro_clock": {"title": "经典 · 辉光管座钟", "description": "复古辉光管时钟", "credits": [_CREDIT_NIXIE]},
}

_META = re.compile(r"<meta\s+name=[\"'](?:screen|neos75):(title|description|category|options|variants|actions|credit|credits)[\"']\s+content=(\"[^\"]*\"|'[^']*')", re.I)
_TITLE = re.compile(r"<title>([^<]+)</title>", re.I)
_INFERRED_QUICK_KEYS = frozenset({"style", "variant", "theme", "mode", "layout", "cover"})


_MAX_CREDITS = 8


def sanitize_credit_url(raw: object) -> str | None:
    """Allow only clean, credential-free HTTPS URLs for page credit links."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > 512 or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.netloc or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.scheme != "https":
        candidate = "https" + candidate[5:]
    return candidate


def _normalize_credits(raw: object) -> list[dict[str, str]]:
    if isinstance(raw, str):
        text = raw.replace("&quot;", '"').replace("&#39;", "'").strip()
        if not text:
            return []
        if text[0] in "[{":
            try:
                return _normalize_credits(json.loads(text))
            except ValueError:
                return []
        return [{"text": text[:160]}]
    items = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in items:
        if isinstance(item, str):
            text = item.strip()[:160]
            label = ""
            url = None
        elif isinstance(item, dict):
            raw_text = item.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                continue
            text = raw_text.strip()[:160]
            raw_label = item.get("label")
            label = raw_label.strip()[:24] if isinstance(raw_label, str) and raw_label.strip() else ""
            url = sanitize_credit_url(item.get("url"))
        else:
            continue
        if not text:
            continue
        key = (label, text, url or "")
        if key in seen:
            continue
        seen.add(key)
        entry: dict[str, str] = {"text": text}
        if label:
            entry["label"] = label
        if url:
            entry["url"] = url
        out.append(entry)
        if len(out) >= _MAX_CREDITS:
            break
    return out


def _normalize_variants(raw_variants: object) -> list[dict]:
    if not isinstance(raw_variants, list):
        return []
    out: list[dict] = []
    for item in raw_variants:
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        opts = item.get("options")
        if not isinstance(label, str) or not label.strip() or not isinstance(opts, dict) or not opts:
            continue
        clean_opts: dict[str, str] = {}
        for k, v in opts.items():
            if not isinstance(k, str) or not k:
                continue
            clean_opts[k] = "" if v is None else str(v)
        if clean_opts:
            out.append({"label": label.strip(), "options": clean_opts})
    return out if len(out) >= 2 else []


def _variants_from_option(opt: dict) -> list[dict]:
    key = opt.get("key")
    if not isinstance(key, str) or not key:
        return []
    kind = opt.get("type")
    if kind == "select":
        choices = opt.get("choices") or []
        out = []
        for choice in choices:
            if isinstance(choice, (list, tuple)) and len(choice) >= 2:
                val, lbl = str(choice[0]), str(choice[1]).strip()
                if lbl:
                    out.append({"label": lbl, "options": {key: val}})
        return out if len(out) >= 2 else []
    if kind == "bool":
        on_val = str(opt.get("on", "1"))
        off_val = str(opt.get("off", ""))
        on_lbl = str(opt.get("on_label") or opt.get("label") or key).strip()
        off_lbl = str(opt.get("off_label") or "关闭").strip()
        return [{"label": on_lbl, "options": {key: on_val}}, {"label": off_lbl, "options": {key: off_val}}]
    return []


def resolve_variants(options: Sequence[dict], raw_variants: object = None) -> list[dict]:
    """Derive quick-switch style variants from explicit `neos75:variants`, `quick: true`, or clean defaults."""
    explicit = _normalize_variants(raw_variants)
    if explicit:
        return explicit
    for opt in options:
        if opt.get("quick") is True:
            derived = _variants_from_option(opt)
            if 2 <= len(derived) <= 6:
                return derived
    # Zero-config inference for custom pages that define a style/theme/mode select without `quick: true`.
    for opt in options:
        if opt.get("quick") is False:
            continue
        if opt.get("type") == "select" and str(opt.get("key", "")).lower() in _INFERRED_QUICK_KEYS:
            derived = _variants_from_option(opt)
            if 2 <= len(derived) <= 4:
                return derived
    if len(options) == 1 and options[0].get("quick") is not False:
        derived = _variants_from_option(options[0])
        if 2 <= len(derived) <= 4:
            return derived
    return []


def _option_default(opt: dict) -> str:
    kind = opt.get("type")
    if kind == "bool":
        on_val = str(opt.get("on", "1"))
        off_val = str(opt.get("off", ""))
        if on_val == "":
            return on_val
        if off_val == "":
            return off_val
        return on_val if opt.get("default") else off_val
    if "default" in opt and opt["default"] is not None:
        return str(opt["default"])
    if kind == "select" and opt.get("choices"):
        first = opt["choices"][0]
        if isinstance(first, (list, tuple)) and first:
            return str(first[0])
    return ""


def _effective_option(key: str, current: dict[str, str], opt_by_key: dict[str, dict]) -> str:
    if key in current and current[key] not in ("", None):
        return str(current[key])
    opt = opt_by_key.get(key)
    return _option_default(opt) if opt is not None else ""


def _expand_aliases(options: dict[str, str], widget_info: dict) -> dict[str, str]:
    """Expand old option values declared by a page. Explicit sibling options take precedence."""
    expanded = dict(options)
    for opt in widget_info.get("options") or []:
        aliases = opt.get("aliases")
        key = opt.get("key")
        if not isinstance(aliases, dict) or key not in options:
            continue
        alias = aliases.get(options[key])
        if isinstance(alias, dict):
            for k, value in alias.items():
                if k == key or k not in options:
                    expanded[k] = str(value)
    return expanded


def active_variant_index(options: dict[str, str], widget_info: dict) -> int | None:
    """Index of the matching variant for `options`, or None if custom options don't match any preset."""
    variants = widget_info.get("variants") or []
    if not variants:
        return None
    options = _expand_aliases(options, widget_info)
    opt_by_key = {o["key"]: o for o in (widget_info.get("options") or []) if isinstance(o, dict) and "key" in o}
    for idx, variant in enumerate(variants):
        vopts = variant.get("options") or {}
        if vopts and all(_effective_option(k, options, opt_by_key) == _effective_option(k, vopts, opt_by_key)
                         for k in vopts):
            return idx
    return None


def active_variant_label(options: dict[str, str], widget_info: dict) -> str | None:
    idx = active_variant_index(options, widget_info)
    if idx is None:
        return None
    return str(widget_info["variants"][idx]["label"])


def apply_variant(entry: str, variant: dict, widget_info: dict) -> str:
    """Merge a variant's options into `entry`, omitting default values to keep entries canonical."""
    name, current = split(entry)
    merged = _expand_aliases(current, widget_info)
    opt_by_key = {o["key"]: o for o in (widget_info.get("options") or []) if isinstance(o, dict) and "key" in o}
    for key, value in (variant.get("options") or {}).items():
        val = "" if value is None else str(value)
        opt = opt_by_key.get(key)
        default_val = _option_default(opt) if opt is not None else ""
        if val == default_val or val == "":
            merged.pop(key, None)
        else:
            merged[key] = val
    return join(name, merged)


def cycle_entry_variant(entry: str, dirs: Sequence[Path] = (), step: int = 1) -> tuple[str, str] | None:
    """Advance `entry` to the next declared quick-switch variant, returning `(new_entry, label)` or None."""
    name, options = split(entry)
    path = library.widgets(dirs).get(name)
    if path is None:
        return None
    info = describe(name, path, dirs)
    variants = info.get("variants") or []
    if len(variants) < 2:
        return None
    current = active_variant_index(options, info)
    next_idx = 0 if current is None else (current + step) % len(variants)
    chosen = variants[next_idx]
    return apply_variant(entry, chosen, info), str(chosen["label"])


_DESCRIBE_CACHE: dict[str, tuple[int, int, dict]] = {}
_GROUPS_CACHE: tuple[Path, Path, tuple[tuple[str, str], ...]] | None = None


def _norm(p: Path) -> str:
    return os.path.normcase(os.path.abspath(p))


def _group(path: Path, dirs: Sequence[Path]) -> str:
    global _GROUPS_CACHE
    roots = (library.ROOT, library.CUSTOM_DIR)
    if _GROUPS_CACHE is None or _GROUPS_CACHE[:2] != roots:
        _GROUPS_CACHE = (
            roots[0],
            roots[1],
            (
                ("neos", _norm(roots[0] / "design" / "neos")),
                ("classic", _norm(roots[0] / "design" / "widgets")),
                ("custom", _norm(roots[1])),
            ),
        )
    parent = _norm(path.parent)
    for key, folder in _GROUPS_CACHE[2]:
        if parent == folder:
            return key
    return "extra"


def _resolve_category(name: str, raw_category: object, group: str) -> str:
    if isinstance(raw_category, str):
        cand = raw_category.strip().lower()
        if cand in CATEGORY_LABELS:
            return cand
    builtin = BUILTIN_CATEGORY.get(name)
    if builtin is not None:
        return builtin[0]
    return "custom"


def describe(name: str, path: Path, dirs: Sequence[Path] = ()) -> dict:
    """Library entry of one widget: name, title, description, group, category, options, fps, status bar, file."""
    cache_key = _norm(path)
    try:
        st = path.stat()
    except OSError:
        st = None
    if st is not None:
        cached = _DESCRIBE_CACHE.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2]["name"] == name:
            out = dict(cached[2])
            out["path"] = str(path)
            out["group"] = _group(path, dirs)
            return out
    info = dict(BUILTIN.get(name, {}))
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(65536)
    except OSError:
        head = ""
    meta_credits: list[dict[str, str]] = []
    for key, raw in _META.findall(head):
        value = raw[1:-1]
        kl = key.lower()
        if kl == "options":
            try:
                options = json.loads(value.replace("&quot;", '"'))
            except ValueError:
                continue
            if isinstance(options, list):
                info["options"] = [o for o in options if isinstance(o, dict) and isinstance(o.get("key"), str)]
        elif kl == "variants":
            try:
                variants = json.loads(value.replace("&quot;", '"'))
            except ValueError:
                continue
            if isinstance(variants, list):
                info["variants"] = variants
        elif kl == "actions":
            parsed_actions = normalize_page_actions(value.replace("&quot;", '"').replace("&#39;", "'"))
            if parsed_actions:
                info["actions"] = parsed_actions
        elif kl in ("credit", "credits"):
            meta_credits.extend(_normalize_credits(value))
        else:
            info[kl] = value
    if meta_credits:
        info["credits"] = _normalize_credits(meta_credits)
    if "title" not in info:
        match = _TITLE.search(head)
        info["title"] = match.group(1).strip() if match else name
    attrs = library.page_attributes(path)

    def rate(key: str) -> float:
        try:
            return float(attrs.get(key, "0"))
        except ValueError:
            return 0

    start, limit = page_rates(rate("data-fps"), rate("data-max-fps"))
    editor = attrs.get("data-media-editor", "")
    quality = attrs.get("data-quality", "").strip()
    options_list = info["options"] if "options" in info else _editor_options(editor)
    variants_list = resolve_variants(options_list, info.get("variants"))
    actions_list = info.get("actions", [])
    control_val = attrs.get("data-control", "").strip().lower() or None
    group = _group(path, dirs)
    category = _resolve_category(name, info.get("category"), group)
    entry = {
        "name": name,
        "title": info["title"],
        "description": info.get("description", ""),
        "credits": _normalize_credits(info.get("credits")),
        "group": group,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "options": options_list,
        "variants": variants_list,
        "actions": actions_list,
        "control": control_val,
        "fps": start,
        "adaptive": start < limit,
        "status_bar": attrs.get("data-status", "").lower() != "off",
        "quality": int(quality) if re.fullmatch(r"[0-9]{1,3}", quality) else None,
        "media_editor": editor if editor in ("image", "media") else "",
        "native_media": "raster" if attrs.get("data-native-media") == "raster" else "",
        "path": str(path),
        "mtime": st.st_mtime if st is not None else 0,
    }
    if group == "neos":
        from ..live import contracts
        for cap in ("screen.pip@1", "radio.playback@1"):
            if contracts.uses(path, cap):
                entry["native_control"] = contracts.BUILTINS[cap].topic
    if group in ("custom", "extra"):
        from ..live import feeds
        if feeds.has_companion(path):
            from ..live import plugins
            entry["companion"] = feeds.companion_id(path)
            if service := plugins.binding(path):
                entry["service"] = {**service, "plugin": path.parent.name}
    if start < limit < MAX_FPS:
        entry["max_fps"] = limit
    if (spec := attrs.get("data-feeds")):
        declared = [t for t in re.split(r"[\s,]+", spec.strip()) if t]
        if declared:
            entry["feeds"] = declared
    if st is not None:
        _DESCRIBE_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, dict(entry))
    return entry


def widgets(dirs: Sequence[Path] = ()) -> list[dict]:
    group_order = {"neos": 0, "custom": 1, "extra": 2, "classic": 3}
    entries = [describe(name, path, dirs) for name, path in library.widgets(dirs).items()]
    return sorted(
        entries,
        key=lambda e: (
            CATEGORY_ORDER.get(e["category"], 99),
            group_order.get(e["group"], 9),
            BUILTIN_CATEGORY.get(e["name"], ("", 999))[1],
            e["name"],
        ),
    )


def split(entry: str) -> tuple[str, dict[str, str]]:
    """`neos_photo?src=a.jpg&full=1` -> ("neos_photo", {"src": "a.jpg", "full": "1"})."""
    name, _, query = entry.partition("?")
    return name, dict(parse_qsl(query, keep_blank_values=True))


def join(name: str, options: dict[str, str] | None = None) -> str:
    """The inverse of `split`; empty values are left out. Paths keep their slashes and colons readable;
    spaces become %20, not '+' (the runner hands the query to the page as it is, and a '+' would reach the
    page as a literal plus once the runner escapes it)."""
    options = {k: v for k, v in (options or {}).items() if v not in ("", None)}
    return name + ("?" + urlencode(options, safe=":/\\,", quote_via=quote) if options else "")


def selection(entries: Sequence[str], dirs: Sequence[Path] = ()) -> list[dict]:
    """The selected pages with their knob position label and title."""
    library_ = library.widgets(dirs)
    out = []
    for i, entry in enumerate(entries):
        name, options = split(entry)
        path = library_.get(name)
        info = describe(name, path, dirs) if path else None
        title = info["title"] if info else name
        variant_label = active_variant_label(options, info) if info else None
        if info:
            options = _expand_aliases(options, info)
        out.append({"entry": entry, "name": name, "options": options, "label": library.page_label(i),
                    "position": library.STOCK_PAGES + 1 + i, "title": title, "known": path is not None,
                    "variant_label": variant_label})
    return out
