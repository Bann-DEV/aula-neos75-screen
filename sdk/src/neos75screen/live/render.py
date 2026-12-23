"""Select the desktop's loopback renderer when available, otherwise launch standalone Chromium."""
from __future__ import annotations

import contextlib
import copy
import http.client
import io
import json
import os
import socket
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import quote, urlsplit

from PIL import Image

from . import cdp
from .cdp import update_widget

_lock = threading.Lock()
_registered: dict | None = None
_disabled_env: tuple[str, str] | None = None
_unavailable: dict | None = None
_generation = 0


def _config(url: str, token: str, capabilities: dict | None = None) -> dict:
    parts = urlsplit(url)
    if (parts.scheme != "http" or not parts.port or parts.netloc != f"127.0.0.1:{parts.port}"
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("render bridge must be a 127.0.0.1 HTTP origin with an explicit port")
    if not token or not token.isascii() or not token.isprintable() or token.strip() != token:
        raise ValueError("invalid render bridge token")
    if capabilities is not None and not isinstance(capabilities, dict):
        raise ValueError("invalid render bridge capabilities")
    return {"url": url.rstrip("/"), "token": token, "capabilities": copy.deepcopy(capabilities or {})}


def register_bridge(url: str, token: str, capabilities: dict | None = None) -> None:
    global _registered, _unavailable, _generation
    config = _config(url, token, capabilities)
    with _lock:
        old = _current()
        if old and (old["url"], old["token"]) != (config["url"], config["token"]):
            _release_pages(old)
        if old != config or _unavailable is not None:
            _generation += 1
        _registered, _unavailable = config, None


def _env() -> tuple[str, str]:
    return os.getenv("NEOS75_RENDER_BRIDGE_URL", ""), os.getenv("NEOS75_RENDER_BRIDGE_TOKEN", "")


def _current() -> dict | None:
    """Read under _lock. A DELETE overrides the environment credentials it removed."""
    if _registered is not None:
        return _registered
    env = _env()
    if env != _disabled_env and all(env):
        with contextlib.suppress(ValueError):
            return _config(*env)
    return None


def _release_pages(info: dict) -> None:
    # The previous desktop may already have exited.
    with contextlib.suppress(cdp.CDPError):
        ElectronBridgeBrowser(info).request("DELETE", "/pages", timeout=1)


def clear_bridge() -> None:
    global _registered, _disabled_env, _unavailable, _generation
    with _lock:
        if old := _current():
            _release_pages(old)
            _generation += 1
        _registered, _disabled_env, _unavailable = None, _env(), None


def bridge_info() -> dict | None:
    """Private connection information. Never include the token in service status."""
    with _lock:
        return copy.deepcopy(_current())


def generation() -> int:
    """Long-lived render workers reopen tabs after a registration change."""
    with _lock:
        return _generation


def render_backend() -> str:
    with _lock:
        info = _current()
        return "electron" if info and info != _unavailable else "cdp"


class ElectronBridgeBrowser:
    def __init__(self, info: dict) -> None:
        self._port = urlsplit(info["url"]).port
        self._headers = {"X-Neos75-Render-Token": info["token"], "Content-Type": "application/json"}
        self._pages: set[ElectronBridgePage] = set()
        self._lock = threading.Lock()
        self._closed = False
        # Keep one idle socket for the two requests per live frame. Page events use
        # an independent stream and concurrent callers never share an in-flight request.
        self._idle_lock = threading.Lock()
        self._idle: http.client.HTTPConnection | None = None
        self._idle_until = 0.0

    def _open(self, method: str, path: str, body: dict | None,
              timeout: float, *, reuse: bool = False) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        conn = None
        if reuse:
            with self._idle_lock:
                conn, self._idle = self._idle, None
                if conn is not None and time.monotonic() >= self._idle_until:
                    conn.close()
                    conn = None
        if conn is None:
            conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=timeout)
        try:
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request(method, path, json.dumps(body) if body is not None else None, self._headers)
            res = conn.getresponse()
            if res.status != 200:
                with res:
                    raise cdp.CDPError(f"render bridge {res.status}: {res.read(4096).decode(errors='replace')}")
            return conn, res
        except BaseException:
            conn.close()
            raise

    def request(self, method: str, path: str, body: dict | None = None, timeout: float = 30,
                *, binary: bool = False) -> Any:
        reuse = path.endswith(("/evaluate", "/screenshot?format=bgra"))
        conn = None
        try:
            conn, res = self._open(method, path, body, timeout, reuse=reuse)
            with res:
                data = res.read()
                result = data if binary else json.loads(data)
            if reuse and not res.will_close and conn.sock is not None:
                with self._idle_lock:
                    if not self._closed and self._idle is None:
                        self._idle, conn = conn, None
                        self._idle_until = time.monotonic() + 1.0
            return result
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # A failed evaluation may already have consumed page input. Never replay it.
            raise cdp.CDPError(f"render bridge {path}: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    def session_events(self, idle: bool, stopped: threading.Event):
        """Receive lock transitions and optional idle seconds until the desktop closes the stream."""
        conn, res = self._open("GET", f"/session?idle={int(idle)}", None, 8)
        with contextlib.closing(conn), res:
            for line in res:
                if stopped.is_set():
                    return
                if line.startswith(b"data:"):
                    yield json.loads(line[5:])

    def new_page(self, width: int = 480, height: int = 360, scale: float = 1, **_: object) -> ElectronBridgePage:
        with self._lock:
            if self._closed:
                raise cdp.CDPError("browser closed")
            result = self.request("POST", "/pages", {"width": width, "height": height, "scale": scale})
            page = ElectronBridgePage(self, str(result["id"]), width, height)
            self._pages.add(page)
            return page

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pages = list(self._pages)
        with self._idle_lock:
            if self._idle is not None:
                self._idle.close()
                self._idle = None
        for page in pages:
            page.close()


class ElectronBridgePage:
    def __init__(self, browser: ElectronBridgeBrowser, page_id: str, width: int, height: int) -> None:
        self.browser = browser
        self._path = "/pages/" + quote(page_id, safe="")
        self._size = width, height
        self._listeners: list[Callable[[str, dict], None]] = []
        self._events: http.client.HTTPConnection | None = None
        self._lock = threading.Lock()
        self._closed = False

    def goto(self, url: str, timeout: float = 20, *, allow_pending: bool = False) -> None:
        self.browser.request("POST", self._path + "/goto",
                             {"url": url, "timeout": timeout, "allow_pending": allow_pending}, timeout + 1)

    def evaluate(self, function: str, arg: object = None, timeout: float | None = None) -> object:
        # Live updates wait up to 3 s for fonts. Leave time for the bridge's
        # watchdog (+1 s) to report a stalled script before the socket expires.
        script_timeout = 5 if timeout is None else timeout
        return self.browser.request("POST", self._path + "/evaluate",
                                    {"function": function, "arg": arg, "timeout": script_timeout},
                                    7 if timeout is None else timeout)

    def wait_for_function(self, expression: str, timeout: float = 5, poll: float = 0.05) -> None:
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            if self.evaluate(f"() => !!({expression})", timeout=remaining):
                return
            time.sleep(min(poll, remaining))
        raise cdp.CDPError(f"waiting for {expression!r}: still false after {timeout} s")

    def screenshot(self) -> bytes:
        return self.browser.request("GET", self._path + "/screenshot?format=png", binary=True)

    def screenshot_image(self) -> Image.Image:
        raw = self.browser.request("GET", self._path + "/screenshot?format=bgra", binary=True)
        width, height = self._size
        if len(raw) != width * height * 4:
            raise cdp.CDPError(f"invalid BGRA length {len(raw)} for {width}x{height}")
        return Image.frombytes("RGB", self._size, raw, "raw", "BGRX")

    def send(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        return self.browser.request("POST", self._path + "/cdp", {"method": method, "params": params or {}}, timeout)

    def on(self, callback: Callable[[str, dict], None]) -> None:
        # Complete the SSE handshake before the caller enables the CDP event domains.
        with self._lock:
            if self._closed:
                raise cdp.CDPError("page closed")
            if self._events is None:
                try:
                    conn, res = self.browser._open("GET", self._path + "/events", None, 5)
                except (OSError, http.client.HTTPException) as exc:
                    raise cdp.CDPError(f"render events: {exc}") from exc
                if conn.sock:
                    conn.sock.settimeout(None)
                self._events = conn
                threading.Thread(target=self._read_events, args=(conn, res), daemon=True, name="render-events").start()
            self._listeners.append(callback)

    def _read_events(self, conn: http.client.HTTPConnection, res: http.client.HTTPResponse) -> None:
        try:
            with contextlib.closing(conn), res:
                for line in res:
                    if not line.startswith(b"data:"):
                        continue
                    event = json.loads(line[5:])
                    with self._lock:
                        listeners = self._listeners.copy()
                    for callback in listeners:
                        with contextlib.suppress(Exception):
                            callback(event["method"], event.get("params", {}))
        except (OSError, http.client.HTTPException, ValueError):
            pass  # Server shutdown or page.close() interrupted the stream.

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._events and self._events.sock:
                with contextlib.suppress(OSError):
                    self._events.sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(cdp.CDPError):
            self.browser.request("DELETE", self._path, timeout=3)
        with self.browser._lock:
            self.browser._pages.discard(self)


Browser = cdp.Browser | ElectronBridgeBrowser


def open_widget(page: cdp.Page | ElectronBridgePage, url: str, *, timeout: float = 5) -> None:
    """Wait once for optional asynchronous setup, never on each live frame."""
    page.goto(url, timeout=timeout, allow_pending=True)
    page.evaluate("""async () => {
        const ready = window.neos75Ready;
        if (!ready || typeof ready.then !== 'function') return;
        let timer;
        try {
            await Promise.race([ready, new Promise(r => { timer = setTimeout(r, 3000); })]);
        } catch (error) {
            console.warn('neos75Ready:', error);
        } finally { clearTimeout(timer); }
    }""")


def wait_for_paint(page: cdp.Page | ElectronBridgePage, timeout: float = 0.6) -> None:
    """Settle a still capture after data injection. Broken images and throttled tabs cannot block it."""
    page.evaluate("""async ms => {
        const paint = async () => {
            const images = Array.from(document.images).filter(img => img.currentSrc || img.src);
            await Promise.allSettled(images.map(img => img.decode()));
            await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        };
        let timer;
        try {
            await Promise.race([paint(), new Promise(r => { timer = setTimeout(r, ms); })]);
        } finally { clearTimeout(timer); }
    }""", round(timeout * 1000))


def launch(args: Sequence[str] = (), *, executable: str | os.PathLike | None = None, timeout: float = 30,
           prefer_bridge: bool = True) -> Browser:
    global _unavailable
    info = bridge_info() if prefer_bridge else None
    if info:
        browser = ElectronBridgeBrowser(info)
        try:
            health = browser.request("GET", "/health", timeout=min(timeout, 1))
            if not isinstance(health, dict) or health.get("ok") is not True:
                raise cdp.CDPError("invalid render bridge health response")
        except cdp.CDPError:
            with _lock:
                if _current() == info:
                    _unavailable = info
        else:
            with _lock:
                if _current() == info:
                    _unavailable = None
            return browser
    if executable is None and timeout == 30:
        return cdp.launch(args)
    return cdp.launch(args, executable=executable, timeout=timeout)


def screenshot_image(page: cdp.Page | ElectronBridgePage) -> Image.Image:
    capture = getattr(page, "screenshot_image", None)
    if capture is not None:
        return capture()
    with Image.open(io.BytesIO(page.screenshot())) as image:
        return image.convert("RGB")
