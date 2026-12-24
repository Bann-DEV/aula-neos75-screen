"""`neos75d`: localhost-only HTTP/JSON API over the engine (see API.md next to this file).

Security: local connections only, Host checks, service credentials for management, and separate
scoped credentials for paired clients and radio playback.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import secrets
import signal
import socket
import sys
import tempfile
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ..live import capabilities as capabilities_mod, feeds as feeds_mod, render
from . import API_VERSION, DEFAULT_PORT
from .engine import Engine, dumps
from .paths import Settings, cache_dir, discovery_file
from .preview import Previewer, thumbnail
from . import radio_stream
from .plugin_host import PluginHost

SSE_PING_S = 15.0


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _HTTPServer(ThreadingHTTPServer):
    # Startup can issue a library of thumbnail requests alongside all worker heartbeats.
    request_queue_size = 128

    # http.server sets SO_REUSEADDR, which on Windows lets a second process bind the same port: two services
    # (e.g. with different NEOS75_HOME) then silently shared 47575. Own the port exclusively instead.
    allow_reuse_address = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Service:
    """The HTTP server plus the engine; `serve_forever` blocks until `shutdown`."""

    def __init__(self, engine: Engine, port: int = DEFAULT_PORT, token: str | None = None,
                 discovery: Path | None = None, poll_interval: float = 0.05) -> None:
        self.engine = engine
        self.streams = radio_stream.RadioStreams()
        self.token = token or secrets.token_urlsafe(24)
        self.discovery = discovery
        self.poll_interval = poll_interval
        try:
            self.httpd = _HTTPServer(("127.0.0.1", port), _handler(self))
        except OSError:
            if port != DEFAULT_PORT:
                raise
            # another program has the default port: any free one (clients find it in the discovery file)
            self.httpd = _HTTPServer(("127.0.0.1", 0), _handler(self))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.plugins = PluginHost(engine, self.port)
        self.stopping = threading.Event()

    def write_discovery(self) -> None:
        if self.discovery is None:
            return
        self.discovery.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.discovery.parent,
                                         delete=False) as tmp:
            json.dump({"port": self.port, "token": self.token, "pid": os.getpid(),
                       "fake": self.engine.fake, "api": API_VERSION}, tmp)
        Path(tmp.name).replace(self.discovery)

    def remove_discovery(self) -> None:
        if self.discovery is None:
            return
        try:
            data = json.loads(self.discovery.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid():
                self.discovery.unlink()
        except (OSError, ValueError):
            pass

    def serve_forever(self) -> None:
        self.write_discovery()
        try:
            threading.Thread(target=self.plugins.monitor, name="neos75d-plugins", daemon=True).start()
            self.httpd.serve_forever(poll_interval=self.poll_interval)
        finally:
            self.plugins.close()
            self.remove_discovery()

    def start_background(self) -> threading.Thread:
        thread = threading.Thread(target=self.serve_forever, name="neos75d-http", daemon=True)
        thread.start()
        return thread

    def shutdown(self) -> None:
        if self.stopping.is_set():
            return
        self.stopping.set()
        self.plugins.close()
        self.engine.close()
        threading.Thread(target=self.httpd.shutdown, daemon=True).start()

    # --- routes --------------------------------------------------------------------------------------

    def route(self, method: str, path: str, query: dict, body: object) -> tuple[int, str, bytes] | dict | list:
        e = self.engine
        if (method, path) == ("GET", "/api/status"):
            return e.status(self.port)
        if path == "/api/media/now-playing":
            if method == "POST":
                return e.set_now_playing(body)
            if method == "DELETE":
                return e.clear_now_playing()
        def _call_cap(fn, *, unknown_name: str | None = None):  # noqa: ANN001, ANN202
            try:
                return fn()
            except KeyError as exc:
                label = unknown_name if unknown_name is not None else (exc.args[0] if exc.args else exc)
                raise ApiError(404, f"未知能力：{label}") from exc
            except (capabilities_mod.CapabilityOfflineError, capabilities_mod.StateError) as exc:
                raise ApiError(exc.status, str(exc)) from exc
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc

        if path == "/api/capabilities" and method == "GET":
            return {
                "v": feeds_mod.FEED_VERSION,
                "capabilities": e.list_capabilities(),
                "contracts": e.registry.describe()[0],
                "external_families": list(feeds_mod.EXTERNAL_PREFIXES),
            }
        if path.startswith("/api/capabilities/"):
            rest = path[len("/api/capabilities/"):]
            suffix = next((s for s in ("/refresh", "/clear", "/action") if method == "POST" and rest.endswith(s)), "")
            if suffix or method == "PUT":
                name = unquote(rest[:-len(suffix)] if suffix else rest)
                if not name or "/" in name:
                    raise ApiError(400, "能力名称无效")
                if suffix == "/refresh":
                    return _call_cap(lambda: e.refresh_capability(name), unknown_name=name)
                if suffix == "/clear":
                    return _call_cap(lambda: e.clear_capability(name), unknown_name=name)
                if suffix == "/action":
                    if not isinstance(body, dict):
                        raise ApiError(400, "请求体必须是 JSON 对象")
                    action_name = _field(body, "action", str)
                    params = body.get("params")
                    if params is not None and not isinstance(params, dict):
                        raise ApiError(400, "'params' must be dict")
                    return _call_cap(lambda: e.invoke_capability(name, str(action_name), params), unknown_name=name)
                if not isinstance(body, dict):
                    raise ApiError(400, "配置必须是 JSON 对象")
                return _call_cap(lambda: e.update_capability(name, body), unknown_name=name)
        if path == "/api/widget/feeds" and method == "GET":
            return e.list_feeds()
        if path == "/api/widget/state" and method == "GET":
            return {"namespaces": e.widget_state_list()}
        if path.startswith("/api/widget/state/"):
            ns = unquote(path[len("/api/widget/state/"):])
            if not ns or "/" in ns:
                raise ApiError(400, "状态命名空间路径无效")
            if method == "GET":
                return _call_cap(lambda: e.widget_state_get(ns))
            if method == "PUT":
                if not isinstance(body, dict):
                    raise ApiError(400, "状态内容必须是 JSON 对象")
                return _call_cap(lambda: e.widget_state_set(ns, body))
            if method == "PATCH":
                if not isinstance(body, dict):
                    raise ApiError(400, "状态补丁必须是 JSON 对象")
                return _call_cap(lambda: e.widget_state_patch(ns, body))
            if method == "DELETE":
                return _call_cap(lambda: e.widget_state_delete(ns))
        if (method, path) == ("POST", "/api/screen/action"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            raw_action, raw_trigger = body.get("action"), body.get("trigger")
            target = raw_action if isinstance(raw_action, str) and raw_action.strip() else raw_trigger
            if not isinstance(target, str) or not target.strip():
                raise ApiError(400, "'action' or 'trigger' is required")
            params = body.get("params")
            if params is not None and not isinstance(params, dict):
                raise ApiError(400, "'params' must be dict")
            return _call_cap(lambda: e.trigger_screen_action(target, params=params))
        if (method, path) == ("POST", "/api/screen/verify"):
            if not isinstance(body, dict) or not isinstance(body.get("session_id"), str) or not body["session_id"]:
                raise ApiError(400, "需要当前屏幕的 session_id")
            try:
                return e.verify_display(body["session_id"])
            except RuntimeError as exc:
                raise ApiError(409, str(exc)) from exc
        if (method, path) == ("PUT", "/api/screen/backlight"):
            from ..errors import Neos75Error
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            if body.get("restore") is True:
                percent = None
            elif "percent" in body:
                percent = body["percent"]
            else:
                raise ApiError(400, "'percent' (0..100 or null) or 'restore': true is required")
            try:
                return e.set_screen_backlight(percent)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc
            except (PermissionError, RuntimeError) as exc:
                raise ApiError(409, str(exc)) from exc
            except (Neos75Error, OSError) as exc:
                raise ApiError(502, f"实时背光调节失败：{exc}") from exc
        if (method, path) == ("GET", "/api/screen/diag"):
            from ..errors import Neos75Error
            try:
                return e.screen_diag()
            except (PermissionError, RuntimeError) as exc:
                raise ApiError(409, str(exc)) from exc
            except (Neos75Error, OSError) as exc:
                raise ApiError(502, f"读取屏幕硬件诊断失败：{exc}") from exc
        if path.startswith("/api/widget/feeds/"):
            raw_channel = unquote(path[len("/api/widget/feeds/"):])
            if not raw_channel or "/" in raw_channel:
                raise ApiError(400, "频道路径无效")
            try:
                if method == "PUT":
                    return e.push_feed(raw_channel, body)
                if method == "DELETE":
                    return e.clear_feed(raw_channel, part=_q(query, "part") or None)
            except feeds_mod.FeedError as exc:
                raise ApiError(exc.status, str(exc)) from exc
        if path == "/api/media/system":
            if method == "GET":
                return e.system_media_status()
            if method == "DELETE":
                return e.uninstall_system_media()
            if method == "POST":
                source = body.get("source") if isinstance(body, dict) else None
                if source is not None and not isinstance(source, str):
                    raise ApiError(400, "source 必须是路径")
                try:
                    return e.install_system_media(source or None)
                except (RuntimeError, ValueError) as exc:
                    raise ApiError(409, str(exc)) from exc
        if path == "/api/render/bridge":
            if method == "POST":
                render.register_bridge(_field(body, "url", str), _field(body, "token", str), body.get("capabilities"))
                return {"ok": True}
            if method == "DELETE":
                render.clear_bridge()
                return {"ok": True}
        if (method, path) == ("GET", "/api/widgets"):
            return e.widgets()
        if (method, path) == ("GET", "/api/pages"):
            return e.selection()
        if (method, path) == ("PUT", "/api/pages"):
            return e.set_pages(_field(body, "pages", list))
        if (method, path) == ("POST", "/api/pages/add"):
            entries = e.pages()
            entry = _field(body, "entry", str)
            position = body.get("position", len(entries)) if isinstance(body, dict) else len(entries)
            if not isinstance(position, int) or not 0 <= position <= len(entries):
                raise ApiError(400, "position out of range")
            entries.insert(position, entry)
            return e.set_pages(entries)
        if (method, path) == ("POST", "/api/pages/remove"):
            entries = e.pages()
            entries.pop(_index(body, "index", len(entries)))
            return e.set_pages(entries)
        if (method, path) == ("POST", "/api/pages/move"):
            entries = e.pages()
            item = entries.pop(_index(body, "from", len(entries)))
            entries.insert(_index(body, "to", len(entries) + 1), item)
            return e.set_pages(entries)
        if (method, path) == ("POST", "/api/pages/replace"):
            entries = e.pages()
            entries[_index(body, "index", len(entries))] = _field(body, "entry", str)
            return e.set_pages(entries)
        if (method, path) == ("GET", "/api/preview"):
            return self._preview(query)
        if (method, path) == ("GET", "/api/screen.jpg"):
            jpeg = e.mirror_jpeg()
            if jpeg is None:
                raise ApiError(404, "no frame yet (is the runner running?)")
            return 200, "image/jpeg", jpeg
        if (method, path) == ("POST", "/api/system/power"):
            return e.handle_power_event(_field(body, "event", str))
        if method == "POST" and path in ("/api/runner/start", "/api/runner/stop", "/api/runner/restart"):
            action = path.rsplit("/", 1)[1]
            getattr(e, action)()
            return {"ok": True, "runner": e.status(self.port)["runner"]}
        if (method, path) == ("POST", "/api/notify"):
            if not isinstance(body, dict) or body.keys() - {"text", "source"}:
                raise ApiError(400, "通知仅支持来源和内容")
            source, text = body.get("source", "local"), body.get("text")
            if not all(isinstance(v, str) and v.strip() and v.isprintable() and len(v) <= size
                       for v, size in ((source, 48), (text, 100))):
                raise ApiError(400, "通知来源或内容无效")
            try:
                e.feeds.check_rate("notification")
            except feeds_mod.FeedError as exc:
                raise ApiError(exc.status, str(exc)) from exc
            display = getattr(e._runner, "standby", None)
            return {"accepted": bool(display and display.notify(source, text))}
        if (method, path) == ("GET", "/api/settings"):
            return e.settings.to_dict()
        if (method, path) == ("PUT", "/api/settings"):
            return e.update_settings(body if isinstance(body, dict) else {})
        if path == "/api/plugins" or path.startswith("/api/plugins/"):
            from ..live import plugins
            try:
                if method == "GET" and path == "/api/plugins":
                    return self.plugins.list()
                parts = path.split("/")
                if path == "/api/plugins/sources" and method == "PUT":
                    with plugins.LOCK:
                        e.registry.choose(_field(body, "capability", str), _field(body, "source", str),
                                          _field(body, "consumer", str))
                        e.routes_changed()
                    return {"ok": True}
                if len(parts) == 5 and method == "GET":
                    uid = plugins.identifier(parts[3])
                    pkg = self.plugins.lookup(uid)
                    if not pkg:
                        raise ApiError(404, "插件未安装")
                    if parts[4] == "dependencies":
                        return {key: pkg[key] for key in ("id", "dependencies", "consumers")}
                    if parts[4] == "logs":
                        return {"events": list(self.plugins.history.get(uid, [])), "host": pkg["host"]}
                if len(parts) == 5 and method == "POST":
                    uid, action = parts[3:]
                    if action == "review":
                        return plugins.review(uid)[0]
                    return self.plugins.control(uid, action, body.get("ticket") if isinstance(body, dict) else None)
                if method == "POST" and path in ("/api/plugins/inspect", "/api/plugins/install"):
                    expected = _field(body, "digest", str) if path.endswith("/install") else None
                    spec = plugins.inspect(Path(_field(body, "folder", str)), e.settings.dirs, expected=expected)
                    if expected:
                        with plugins.LOCK:
                            self.plugins.refresh_routes()
                        e.bus.publish("plugin-library")
                    return spec
                if method == "DELETE" and len(parts) == 4:
                    result = self.plugins.remove(parts[3])
                    e.bus.publish("plugin-library")
                    return result
            except OSError as exc:
                raise ApiError(400, "请检查插件目录、插件清单和文件权限") from exc
            raise ApiError(404, "未知的插件操作")
        if path == "/api/companions" and method == "GET":
            return e.companions.status()
        if path == "/api/companions/pair" and method == "POST":
            from ..live import library
            page = library.widgets(e.settings.dirs).get(_field(body, "page", str))
            if not page:
                raise ApiError(404, "找不到此页面")
            return e.companions.begin(page, self.port)
        if path.startswith("/api/companions/") and method == "DELETE":
            return e.companions.revoke(path.removeprefix("/api/companions/"))
        if path == "/api/radio" or path.startswith("/api/radio/"):
            return _call_cap(lambda: self._radio(method, path[len("/api/radio"):], body, query))
        if path == "/api/pip" or path.startswith("/api/pip/"):
            return _call_cap(lambda: self._pip(method, path[len("/api/pip"):], body, query))
        if path.startswith("/api/keyboard/via"):
            return self._keyboard(method, path[len("/api/keyboard/via"):], body, query)
        if (method, path) == ("GET", "/api/knobs"):
            return e.knob_settings()
        if (method, path) == ("PUT", "/api/knobs"):
            if not isinstance(body, dict):
                raise ApiError(400, "body must be the knob settings object")
            try:
                return e.set_knob_settings(body.get("config", body))
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc
        if (method, path) == ("POST", "/api/permissions/refresh"):
            b = body if isinstance(body, dict) else {}
            pane = b.get("pane")
            if pane is not None and not isinstance(pane, str):
                raise ApiError(400, "'pane' must be a string")
            try:
                return e.refresh_permissions(pane)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc
        if (method, path) == ("GET", "/api/log"):
            return list(e.log_lines)
        if (method, path) == ("POST", "/api/knob"):
            direction = _field(body, "direction", int)
            try:
                e.turn_knob(direction)
            except PermissionError as exc:
                raise ApiError(409, str(exc)) from exc
            except RuntimeError as exc:
                raise ApiError(409, str(exc)) from exc
            return {"ok": True}
        if (method, path) in (("POST", "/api/screen/page5"), ("POST", "/api/screen/gif")):
            from ..errors import DeviceLost, DeviceNotFound, Neos75Error
            b = body if isinstance(body, dict) else {}
            media_path = str(_field(b, "path", str)).strip()
            if not media_path:
                raise ApiError(400, "'path' is required")
            try:
                return e.upload_page5_media(
                    media_path,
                    fit=str(b.get("fit") or "cover"),
                    quality=int(b["quality"]) if b.get("quality") is not None else 85,
                    max_frames=int(b["max_frames"]) if b.get("max_frames") is not None else 256,
                    speed=float(b["speed"]) if b.get("speed") is not None else 1.0,
                    max_fps=float(b["max_fps"]) if b.get("max_fps") is not None else None,
                    start_s=float(b["start_s"]) if b.get("start_s") is not None else 0.0,
                    max_duration_s=float(b["max_duration_s"]) if b.get("max_duration_s") is not None else 15.0,
                    zoom=float(b["zoom"]) if b.get("zoom") is not None else 1.0,
                    cx=float(b["cx"]) if b.get("cx") is not None else 0.5,
                    cy=float(b["cy"]) if b.get("cy") is not None else 0.5,
                )
            except (FileNotFoundError, ValueError, TypeError) as exc:
                raise ApiError(400, str(exc)) from exc
            except DeviceLost as exc:
                raise ApiError(409, "屏幕连接已断开，请检查 USB 数据线，重新直连电脑后等待 20 秒再试。") from exc
            except (PermissionError, DeviceNotFound) as exc:
                raise ApiError(409, str(exc)) from exc
            except (Neos75Error, OSError) as exc:
                raise ApiError(502, f"写入键盘 Page 5 失败：{exc}") from exc
        if (method, path) == ("POST", "/api/fake/keyboard"):
            try:
                e.set_fake_keyboard(int(body.get("battery", 76)), bool(body.get("charging")), int(body.get("link", 4)))
            except PermissionError as exc:
                raise ApiError(409, str(exc)) from exc
            return {"ok": True}
        if (method, path) == ("POST", "/api/shutdown"):
            threading.Timer(0.2, self.shutdown).start()
            return {"ok": True}
        raise ApiError(404, f"no route {method} {path}")

    def _keyboard(self, method: str, sub: str, body: object, query: dict) -> dict:
        """The keyboard itself over VIA (keymap, knobs written into the keyboard, lighting, settings)."""
        from .. import via
        kb = self.engine.kb
        b = body if isinstance(body, dict) else {}
        try:
            if (method, sub) == ("GET", ""):
                return kb.state()
            if (method, sub) == ("GET", "/knob-enhance"):
                return kb.knob_enhance_status(live=_q(query, "live") == "1")
            if method == "POST" and sub.startswith("/knob-enhance/") and body is not None and not isinstance(body, dict):
                raise ApiError(400, "增强模式参数应为对象")
            if (method, sub) == ("POST", "/knob-enhance/enable"):
                return self.engine.enable_knob_enhance(layer=b.get("layer", 0), include_press=b.get("include_press", False))
            if (method, sub) == ("POST", "/knob-enhance/restore"):
                return self.engine.restore_knob_enhance(force=b.get("force", False))
            if (method, sub) == ("GET", "/screen-preset"):
                return kb.screen_preset_status(live=True)
            if (method, sub) == ("POST", "/screen-preset/apply"):
                return kb.apply_screen_preset(force=b.get("force", False))
            if (method, sub) == ("POST", "/screen-preset/restore"):
                return kb.restore_screen_preset(force=b.get("force", False))
            if (method, sub) == ("GET", "/catalog"):
                return kb.catalog()
            if (method, sub) == ("GET", "/battery"):
                return {"battery": kb.battery()}
            if (method, sub) == ("PUT", "/key"):
                return kb.set_key(_field(b, "layer", int), _field(b, "row", int), _field(b, "col", int),
                                  _field(b, "keycode", int))
            if (method, sub) == ("PUT", "/swap"):
                return kb.swap_keys(_field(b, "layer", int), _field(b, "first", dict), _field(b, "second", dict))
            if (method, sub) == ("PUT", "/knob"):
                return kb.set_knob(_field(b, "layer", int), _field(b, "encoder", int), _field(b, "gesture", str),
                                   _field(b, "keycode", int))
            if (method, sub) == ("PUT", "/lighting"):
                return self.engine.set_keyboard_lighting(b)
            if (method, sub) == ("PUT", "/system"):
                return {"value": self.engine.set_keyboard_system(_field(b, "item", int),
                                                                 _field(b, "value", int))}
            if (method, sub) == ("PUT", "/macros"):
                return kb.set_macros(_field(b, "macros", list))
            if (method, sub) == ("PUT", "/tapdance"):
                return kb.set_tap_dance(_field(b, "index", int), b)
            if (method, sub) == ("PUT", "/label"):
                return kb.set_label(_field(b, "kind", str), _field(b, "index", int), str(b.get("name") or ""))
            if (method, sub) == ("POST", "/restore"):
                if not kb.backup_path.exists():
                    raise ApiError(409, "还没有键盘备份")
                return self.engine.restore_keyboard_backup()
        except via.KeyboardNotFound as exc:
            raise ApiError(409, "没有找到 Neos75 键盘（有线或 2.4G 接收器）") from exc
        except (via.ForbiddenCommand, ValueError) as exc:
            raise ApiError(400, str(exc)) from exc
        except (via.ViaError, OSError) as exc:
            raise ApiError(502, f"键盘没有响应：{exc}") from exc
        raise ApiError(404, f"no route {method} /api/keyboard/via{sub}")

    def _preview(self, query: dict) -> tuple[int, str, bytes]:
        entry = _q(query, "entry")
        if not entry:
            raise ApiError(400, "entry is required")
        label = _q(query, "label", self.engine.page_label(0))
        width = int(_q(query, "width", "480") or 480)
        if self.engine.previewer is None:
            raise ApiError(503, "previews are disabled")
        try:
            png = self.engine.previewer.render(entry, label=label or None, data=self.engine.preview_data(),
                                              fresh=_q(query, "fresh") == "1", timeout=180)
        except ValueError as exc:
            raise ApiError(404, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - render failure
            self.engine.log(f"preview {entry}: {exc!r}")
            raise ApiError(500, str(exc)) from exc
        return 200, "image/png", thumbnail(png, width)


    def _radio(self, method: str, sub: str, body: object, query: dict) -> object:
        prov = self.engine.radio_provider()
        if prov is None:
            raise ApiError(503, "网络收音机服务未就绪")
        if (method, sub) == ("GET", ""):
            state = prov.snapshot()
            state.pop("stations_full", None)
            return state
        if (method, sub) == ("POST", "/action"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            action = str(_field(body, "action", str))
            params = body.get("params")
            if params is not None and not isinstance(params, dict):
                raise ApiError(400, "'params' must be dict")
            return prov.invoke(action, params)
        if (method, sub) == ("POST", "/playback"):
            return self.streams.start(prov)
        if (method, sub) == ("GET", "/stations"):
            return {"stations": prov.snapshot()["stations_full"]}
        if (method, sub) == ("PUT", "/stations"):
            stations = _field(body, "stations", list)
            return prov.set_stations(stations)
        if (method, sub) == ("POST", "/stations"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            return prov.add_station(body)
        if (method, sub) == ("POST", "/stations/reset"):
            return prov.reset_stations()
        if method == "DELETE" and sub.startswith("/stations/"):
            sid = unquote(sub[len("/stations/"):])
            if not sid or "/" in sid:
                raise ApiError(400, "电台 ID 无效")
            try:
                return prov.remove_station(sid)
            except KeyError as exc:
                raise ApiError(404, f"未找到电台：{sid}") from exc
        if (method, sub) == ("POST", "/import-m3u"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            text = str(_field(body, "text", str))
            group = str(body.get("group") or "自定义")
            replace = bool(body.get("replace", False))
            return prov.import_m3u(text, group=group, replace=replace)
        if (method, sub) == ("GET", "/search"):
            try:
                limit = int(_q(query, "limit", "20") or "20")
            except ValueError:
                limit = 20
            try:
                items = prov.search_radio_browser(
                    _q(query, "q"),
                    country=_q(query, "country"),
                    tag=_q(query, "tag"),
                    limit=limit,
                )
            except RuntimeError as exc:
                raise ApiError(502, str(exc)) from exc
            return {"stations": items}
        if (method, sub) == ("POST", "/probe"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            url = str(body.get("url") or "").strip()
            if not url and isinstance(body.get("id"), str):
                st = prov.get_station_by_id(body["id"])
                if st is None:
                    raise ApiError(404, "未找到电台")
                url = st["url"]
            if not url:
                raise ApiError(400, "需要 url 或 id")
            return prov.probe_stream_url(url)
        raise ApiError(404, f"no radio route for {method} /api/radio{sub}")

    def _pip(self, method: str, sub: str, body: object, query: dict) -> object:
        prov = self.engine.pip_provider()
        if prov is None:
            raise ApiError(503, "画中画投屏服务未就绪")
        if (method, sub) == ("GET", ""):
            return prov.snapshot()
        if (method, sub) == ("PUT", ""):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            return prov.update_settings(body)
        if (method, sub) == ("POST", "/action"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            action = str(_field(body, "action", str))
            params = body.get("params")
            if params is not None and not isinstance(params, dict):
                raise ApiError(400, "'params' must be dict")
            return prov.invoke(action, params)
        if (method, sub) == ("POST", "/status"):
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            return prov.report_status(body)
        if (method, sub) == ("GET", "/latest.jpg"):
            _seq, jpeg = prov.latest_jpeg()
            if jpeg is None:
                raise ApiError(404, "暂无画中画画面")
            return 200, "image/jpeg", jpeg
        raise ApiError(404, f"no pip route for {method} /api/pip{sub}")


def _q(query: dict, key: str, default: str = "") -> str:
    values = query.get(key)
    return values[0] if values else default


def _field(body: object, key: str, kind: type) -> object:
    if not isinstance(body, dict) or key not in body:
        raise ApiError(400, f"'{key}' is required")
    value = body[key]
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ApiError(400, f"'{key}' must be {kind.__name__}")
    return value


def _index(body: object, key: str, size: int) -> int:
    value = _field(body, key, int)
    if not 0 <= value < size:
        raise ApiError(400, f"'{key}' out of range (0..{size - 1})")
    return value


def _handler(service: Service) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "neos75d"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - quiet
            pass

        def _headers(self, status: int, ctype: str, length: int | None,
                     cache_control: str = "no-store", etag: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", cache_control)
            if etag is not None:
                self.send_header("ETag", etag)
            if length is not None:
                self.send_header("Content-Length", str(length))
            else:
                self.send_header("Connection", "close")
            self.end_headers()

        def _send(self, status: int, ctype: str, payload: bytes,
                  cache_control: str = "no-store", etag: str | None = None) -> None:
            self._headers(status, ctype, len(payload), cache_control=cache_control, etag=etag)
            self.wfile.write(payload)

        def _json(self, status: int, data: object) -> None:
            self._send(status, "application/json; charset=utf-8", dumps(data))

        def do_OPTIONS(self) -> None:  # noqa: N802 - CORS preflight (the token is the protection)
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Neos75-Token, X-Pip-Capture")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_PATCH(self) -> None:  # noqa: N802
            self._dispatch("PATCH")

        def _dispatch(self, method: str) -> None:
            url = urlparse(self.path)
            query = parse_qs(url.query)
            try:
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
                if host not in ("127.0.0.1", "localhost"):
                    raise ApiError(403, "bad host")
                if url.path == "/api/health":
                    self._json(200, {"ok": True, "api": API_VERSION, "pid": os.getpid(), "fake": service.engine.fake})
                    return
                if method == "POST" and url.path in ("/api/companion/v1/connect", "/api/companion/v1/sync"):
                    self._companion(url.path.endswith("/connect"))
                    return
                if method == "GET" and url.path.startswith(radio_stream.PREFIX):
                    service.streams.serve(self, url.path.removeprefix(radio_stream.PREFIX),
                                          service.engine.radio_provider(), service.stopping)
                    return
                token = self.headers.get("X-Neos75-Token", "")
                if (not token
                        and url.path not in ("/api/notify", "/api/system/power", "/api/media/now-playing",
                                             "/api/screen/action", "/api/screen/backlight", "/api/screen/verify")
                        and not url.path.startswith("/api/widget/feeds")
                        and not url.path.startswith("/api/widget/state")
                        and not url.path.startswith(("/api/capabilities", "/api/companions", "/api/plugins", "/api/pip", "/api/radio"))):
                    token = _q(query, "token")
                if not secrets.compare_digest(token, service.token):
                    raise ApiError(401, "missing or wrong token (see service.json)")
                if url.path == "/api/events" and method == "GET":
                    self._events(media_only=_q(query, "media") == "1")
                    return
                body = None
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError as exc:
                    raise ApiError(400, "bad Content-Length") from exc
                if length < 0:
                    raise ApiError(400, "bad Content-Length")
                if url.path.startswith(("/api/radio", "/api/pip", "/api/companions", "/api/plugins")) and length > 512 * 1024:
                    self.close_connection = True
                    raise ApiError(413, "页面数据过大")
                if url.path == "/api/pip/frame" and method == "POST":
                    prov = service.engine.pip_provider()
                    if prov is None:
                        raise ApiError(503, "画中画投屏服务未就绪")
                    if length <= 0 or length > prov.max_frame_bytes:
                        raise ApiError(413, f"画中画帧大小无效（上限 {prov.max_frame_bytes} 字节）")
                    raw_frame = self.rfile.read(length)
                    self._json(200, prov.ingest_frame(raw_frame, capture_id=self.headers.get("X-Pip-Capture", "")))
                    return
                if url.path.startswith("/api/widget/feeds") and length > feeds_mod.MAX_FEED_BODY_BYTES:
                    raise ApiError(413, f"推送内容过大（上限 {feeds_mod.MAX_FEED_BODY_BYTES} 字节）")
                if url.path.startswith("/api/widget/state") and length > capabilities_mod.MAX_NAMESPACE_BYTES:
                    raise ApiError(413, f"状态数据过大（上限 {capabilities_mod.MAX_NAMESPACE_BYTES} 字节）")
                if length:
                    try:
                        body = json.loads(self.rfile.read(length).decode("utf-8"))
                    except ValueError as exc:
                        raise ApiError(400, f"bad JSON: {exc}") from exc
                result = service.route(method, url.path, query, body)
                if isinstance(result, tuple):
                    status, ctype, payload = result
                    if url.path == "/api/preview" and status == 200 and _q(query, "fresh") != "1":
                        etag = f'"{hashlib.sha1(payload).hexdigest()[:16]}"'
                        if self.headers.get("If-None-Match") == etag:
                            self._headers(304, ctype, 0, cache_control="private, max-age=60", etag=etag)
                            return
                        self._send(status, ctype, payload, cache_control="private, max-age=60", etag=etag)
                    else:
                        self._send(status, ctype, payload)
                else:
                    self._json(200, result)
            except ApiError as exc:
                self._json(exc.status, {"error": str(exc), "status": exc.status})
            except ValueError as exc:
                self._json(400, {"error": str(exc), "status": 400})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": repr(exc), "status": 500})

        def _companion(self, connect: bool) -> None:
            # A companion credential is never accepted by the normal service router.
            self.close_connection = True
            key = self.headers.get("X-Neos75-Companion", "")
            length = int(self.headers.get("Content-Length") or 0)
            # Avoid a TCP reset on Windows for small rejected requests with unread bodies.
            if not 0 < length <= 64 * 1024:
                raise ApiError(413, "同步内容应在 16 KiB 以内")
            self.connection.settimeout(5)
            raw = self.rfile.read(length)
            if not key or self.headers.get("Origin") is not None:
                raise ApiError(403, "请从本机配套程序连接")
            if length > feeds_mod.MAX_FEED_BODY_BYTES:
                raise ApiError(413, "同步内容应在 16 KiB 以内")
            try:
                body = json.loads(raw.decode("utf-8"))
            except RecursionError as exc:
                raise ApiError(400, "同步内容嵌套过深") from exc
            if not isinstance(body, dict):
                raise ApiError(400, "同步内容必须是 JSON 对象")
            links = service.engine.companions
            try:
                result = links.connect(key) if connect else links.sync(key, body)
            except PermissionError as exc:
                raise ApiError(401, str(exc)) from exc
            except feeds_mod.FeedError as exc:
                raise ApiError(exc.status, str(exc)) from exc
            self._json(200, result)

        def _events(self, *, media_only: bool = False) -> None:
            """Server-sent events: one `data: {json}` per event, a status snapshot first."""
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            sub = service.engine.bus.subscribe()
            try:
                if media_only:
                    for name in ("pip", "radio"):
                        provider = service.engine.capabilities.get(name)
                        if provider:
                            state = provider.snapshot()
                            state.pop("stations_full", None)
                            self._event({"type": name, **state})
                else:
                    self._event({"type": "status", "time": time.time(), **service.engine.status(service.port)})
                last = time.monotonic()
                while not service.stopping.is_set():
                    try:
                        event = sub.get(timeout=max(0, last + SSE_PING_S - time.monotonic()))
                    except queue.Empty:
                        event = None
                    if event is None or time.monotonic() - last >= SSE_PING_S:
                        last = time.monotonic()
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    if event is None:
                        continue
                    if media_only:
                        name = event.get("type")
                        if name not in ("pip", "radio"):
                            continue
                        provider = service.engine.capabilities.get(name)
                        if provider is None:
                            # Unloading a provider also terminates its desktop session.
                            return
                        state = provider.snapshot()
                        state.pop("stations_full", None)
                        event = {"type": name, **state}
                    self._event(event)
                    last = time.monotonic()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                service.engine.bus.unsubscribe(sub)

        def _event(self, event: dict) -> None:
            self.wfile.write(b"data: " + dumps(event) + b"\n\n")
            self.wfile.flush()

    return Handler


def _exit_with_parent(pid: int, stop, log) -> None:  # noqa: ANN001
    """Stop when the process that started the service ends (NEOS75_PARENT_PID, set by the desktop app): a
    killed app (Task Manager, an installer replacing it) must not leave the service holding the keyboard and
    the app's files."""
    if sys.platform != "win32":
        # Electron spawns us directly. Reparenting also detects death before the watcher starts.
        def watch_parent() -> None:
            while os.getppid() == pid:
                time.sleep(0.5)
            log(f"the desktop app (pid {pid}) is gone: stopping")
            stop()

        threading.Thread(target=watch_parent, name="parent-watch", daemon=True).start()
        return
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    handle = kernel32.OpenProcess(0x00100000, False, pid)        # SYNCHRONIZE
    if not handle:
        log(f"app process {pid} not found: the service keeps running on its own")
        return

    def wait() -> None:
        if kernel32.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:    # WAIT_OBJECT_0: it ended
            log(f"the desktop app (pid {pid}) is gone: stopping")
            stop()

    threading.Thread(target=wait, name="parent-watch", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="neos75d", description="Neos75 screen service (localhost API)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"default {DEFAULT_PORT}; 0 picks a free port")
    parser.add_argument("--fake", action="store_true", help="use the protocol-level fake screen (no keyboard needed)")
    parser.add_argument("--no-run", action="store_true", help="do not start the widget runner (settings.run_on_start)")
    parser.add_argument("--no-preview", action="store_true", help="disable page previews (no browser)")
    args = parser.parse_args(argv)
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is not None:
        import faulthandler
        # A native crash (2026-11-08: access violation in _ctypes after 12 min) left no trace in the log; this
        # writes every thread's Python stack to stderr (the app's neos75d.log) before the process dies.
        faulthandler.enable(sys.stderr, all_threads=True)

    from .client import Client, ServiceUnavailable
    try:
        running = Client.discover(timeout=1.0)
        print(f"neos75d is already running (pid {running.info.get('pid')}, port {running.port})", file=sys.stderr)
        return 1
    except ServiceUnavailable:
        pass

    settings = Settings.load()
    previewer = None if args.no_preview else Previewer(cache_dir(), settings.dirs, log=lambda m: engine.log(m))
    engine = Engine(settings, fake=args.fake, previewer=previewer)
    try:
        service = Service(engine, args.port, discovery=discovery_file())
    except OSError as exc:
        print(f"cannot listen on 127.0.0.1:{args.port}: {exc}", file=sys.stderr)
        engine.close()
        return 1

    def stop(*_: object) -> None:
        service.shutdown()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, stop)
    engine.log(f"neos75d listening on http://127.0.0.1:{service.port} ({'fake screen' if args.fake else 'keyboard screen'})")
    # after the keyboard status is known (it is part of the preview key)
    warm = threading.Timer(8.0, lambda: engine.warm_previews())
    warm.daemon = True
    warm.start()
    if settings.run_on_start and not args.no_run:
        engine.start()
    thread = service.start_background()
    parent = os.environ.get("NEOS75_PARENT_PID", "")
    if parent.isdigit():
        _exit_with_parent(int(parent), stop, engine.log)
    while thread.is_alive():
        thread.join(0.5)
    engine.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
