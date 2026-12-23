"""Render backend selection, the HTTP wire contract and browser media regressions (no hardware)."""
from __future__ import annotations

import http.client
import io
import json
import shutil
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from neos75screen import media
from neos75screen.live import cdp, render, runner
from neos75screen.service import check, preview
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.server import Service

URL = "http://127.0.0.1:43121"


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setattr(render, "_registered", None)
    monkeypatch.setattr(render, "_unavailable", None)
    monkeypatch.setattr(render, "_disabled_env", None)
    monkeypatch.setattr(render, "_generation", 0)
    monkeypatch.delenv("NEOS75_RENDER_BRIDGE_URL", raising=False)
    monkeypatch.delenv("NEOS75_RENDER_BRIDGE_TOKEN", raising=False)


def test_registration_and_service_routes(monkeypatch, tmp_path, request):
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
    request.addfinalizer(engine.close)
    service = SimpleNamespace(engine=engine, port=1)
    monkeypatch.setenv("NEOS75_RENDER_BRIDGE_URL", URL)
    assert render.bridge_info() is None
    monkeypatch.setenv("NEOS75_RENDER_BRIDGE_TOKEN", "inherited")
    assert render.bridge_info()["token"] == "inherited"
    body = {"url": URL, "token": "test-render-credentials", "capabilities": {"bgra": True}}
    release = Mock()
    monkeypatch.setattr(render.ElectronBridgeBrowser, "request", release)
    Service.route(service, "POST", "/api/render/bridge", {}, body)
    release.assert_called_once_with("DELETE", "/pages", timeout=1)
    Service.route(service, "POST", "/api/render/bridge", {}, body)
    assert release.call_count == 1
    assert render.bridge_info() == body
    render.bridge_info()["capabilities"].clear()
    assert render.bridge_info()["capabilities"] == {"bgra": True}
    status = Service.route(service, "GET", "/api/status", {}, None)
    assert status["render_backend"] == "electron"
    assert body["token"] not in json.dumps(status)
    with pytest.raises(ValueError):
        render.register_bridge("http://example.org:123", "secret")
    Service.route(service, "DELETE", "/api/render/bridge", {}, None)
    assert release.call_count == 2
    assert render.bridge_info() is None
    assert Service.route(service, "GET", "/api/status", {}, None)["render_backend"] == "cdp"


def test_fallback_after_disconnect_and_explicit_opt_out(monkeypatch):
    fallback = Mock()
    monkeypatch.setattr(cdp, "launch", fallback)
    connect = Mock(side_effect=ConnectionRefusedError())
    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    render.launch(["--test"])
    fallback.assert_called_once_with(["--test"])
    render.register_bridge(URL, "secret")
    render.launch(prefer_bridge=False)
    connect.assert_not_called()
    assert render.launch(["--other"], executable="chrome", timeout=4) is fallback.return_value
    connect.assert_called_once()
    fallback.assert_called_with(["--other"], executable="chrome", timeout=4)
    assert render.render_backend() == "cdp"


def test_http_page_contract(monkeypatch):
    """A local HTTP peer on a socket pair exercises http.client and SSE without reserving a TCP port."""
    requests = []
    pixels = bytes([11, 22, 33, 255])
    short = False
    png = io.BytesIO()
    Image.new("RGB", (1, 1), (33, 22, 11)).save(png, "PNG")
    got_event = threading.Event()
    threads = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def handle_request(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n)) if n else {}
            requests.append((self.command, self.path, body))
            assert self.headers["X-Neos75-Render-Token"] == "private"
            assert self.headers["Host"] == "127.0.0.1:43121"
            if self.path.endswith("/events"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                event = b': connected\n\ndata: {"method":"Log.entryAdded","params":{"text":"hi"}}\n\n'
                self.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
                return
            if self.path.endswith("format=bgra"):
                data = pixels[:-1] if short else pixels
            elif self.path.endswith("format=png"):
                data = png.getvalue()
            elif self.path.endswith("/evaluate"):
                data = b"true"
            elif self.path.endswith("/cdp"):
                data = b'{"text":"css"}'
            elif self.path == "/pages":
                data = b'{"id":"42"}'
            else:
                data = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = handle_request

    def connect(conn):
        client, peer = socket.socketpair()
        conn.sock = client
        client.settimeout(conn.timeout)

        def serve():
            with peer:
                Handler(peer, ("127.0.0.1", 0), None)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        threads.append(thread)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    render.register_bridge(URL, "private")
    with closing(render.launch()) as browser:
        page = browser.new_page(1, 1, 2)
        page.goto("about:blank", timeout=2, allow_pending=True)
        page.on(lambda method, params: got_event.set() if (method, params) == ("Log.entryAdded", {"text": "hi"}) else None)
        assert page.send("CSS.getStyleSheetText", {"styleSheetId": "1"}) == {"text": "css"}
        assert got_event.wait(1)
        assert page.evaluate("x => x", {"ok": True}, timeout=4.5) is True
        assert requests[-1][2] == {"function": "x => x", "arg": {"ok": True}, "timeout": 4.5}
        page.wait_for_function("window.ready")
        assert page.screenshot() == png.getvalue()
        image = render.screenshot_image(page)
        assert image.mode == "RGB" and image.getpixel((0, 0)) == (33, 22, 11)
        assert render.screenshot_image(SimpleNamespace(screenshot=page.screenshot)).tobytes() == image.tobytes()
        short = True
        with pytest.raises(cdp.CDPError, match="BGRA length"):
            page.screenshot_image()
    page.close()
    assert requests[:3] == [
        ("GET", "/health", {}), ("POST", "/pages", {"width": 1, "height": 1, "scale": 2}),
        ("POST", "/pages/42/goto", {"url": "about:blank", "timeout": 2, "allow_pending": True}),
    ]
    assert requests.count(("DELETE", "/pages/42", {})) == 1
    for thread in threads:
        thread.join(1)
        assert not thread.is_alive()


_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntrue"


@pytest.fixture
def live_page(monkeypatch):
    """Use real http.client framing with in-memory sockets and a controllable idle deadline."""
    sockets = []
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(render, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def connect(conn):
        sock = Mock()
        # The four-byte body is both valid JSON and one BGRA pixel.
        sock.makefile.side_effect = lambda *_: io.BytesIO(_OK)
        conn.sock = sock
        sockets.append(sock)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    with closing(render.ElectronBridgeBrowser({"url": URL, "token": "private"})) as browser:
        yield render.ElectronBridgePage(browser, "42", 1, 1), sockets, clock


def test_live_update_has_bounded_script_and_socket_wait(live_page):
    page, sockets, _ = live_page
    render.update_widget(page, {"frame": {"active": True}})
    sock, = sockets
    assert json.loads(sock.sendall.call_args.args[0])["timeout"] == 5
    page.evaluate("() => true")
    sock.settimeout.assert_called_with(7)


def test_live_socket_reuse_refreshes_timeout_and_expires(live_page):
    page, sockets, clock = live_page
    assert page.evaluate("() => true", timeout=4) is True
    first, = sockets
    clock.now += 0.75
    assert page.screenshot_image().size == (1, 1)
    first.settimeout.assert_called_with(30)
    assert sockets == [first]
    # Neither PNG nor generic CDP borrows or replaces the live socket.
    page.screenshot()
    page.send("Page.enable")
    assert len(sockets) == 3 and all(sock.close.called for sock in sockets[1:])
    clock.now += 0.75
    assert page.evaluate("() => true", timeout=1.25) is True
    first.settimeout.assert_called_with(1.25)
    assert first.makefile.call_count == 3 and not first.close.called
    clock.now += 1.01
    page.screenshot_image()
    first.close.assert_called_once()
    assert len(sockets) == 4 and not sockets[-1].close.called
    page.browser.close()
    sockets[-1].close.assert_called_once()


def test_live_socket_honors_connection_close(live_page):
    page, sockets, _ = live_page
    page.screenshot_image()
    first, = sockets
    first.makefile.side_effect = lambda *_: io.BytesIO(
        b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 4\r\n\r\ntrue")
    assert page.evaluate("() => true") is True
    first.close.assert_called_once()
    page.screenshot_image()
    assert len(sockets) == 2


@pytest.mark.parametrize("failure", [
    TimeoutError("timed out"), b"", _OK[:-1],
    b"HTTP/1.1 500 Error\r\nContent-Length: 3\r\n\r\nbad",
], ids=["timeout", "disconnected", "partial-response", "http-error"])
def test_live_socket_drops_failed_evaluation_without_replay(live_page, failure):
    page, sockets, _ = live_page
    page.screenshot_image()
    first, = sockets
    first.makefile.side_effect = failure if isinstance(failure, Exception) else lambda *_: io.BytesIO(failure)
    with pytest.raises(cdp.CDPError):
        page.evaluate("input => window.neos75Update(input)", {"frame": {"inputs": [1]}})
    assert len(sockets) == 1 and first.makefile.call_count == 2
    first.close.assert_called_once()
    assert page.evaluate("() => true") is True
    assert len(sockets) == 2


@pytest.mark.parametrize("close_during_request", [False, True])
def test_live_socket_never_shared_in_flight_or_returned_after_close(live_page, close_during_request):
    page, sockets, _ = live_page
    page.screenshot_image()
    first, = sockets
    started, release = threading.Event(), threading.Event()

    def blocked_response(*_):
        started.set()
        assert release.wait(5)
        return io.BytesIO(_OK)

    first.makefile.side_effect = blocked_response
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(page.evaluate, "() => true")
        try:
            assert started.wait(3)
            page.screenshot_image()
            assert len(sockets) == 2 and not sockets[1].close.called
            if close_during_request:
                page.browser.close()
                sockets[1].close.assert_called_once()
            assert not first.close.called
        finally:
            release.set()
        assert pending.result(timeout=3) is True
    first.close.assert_called_once()
    if not close_during_request:
        page.screenshot_image()
        assert len(sockets) == 2 and sockets[1].makefile.call_count == 2


def test_cdp_retries_only_missing_screenshot_once():
    page = Mock()
    missing = cdp.CDPError("Unable to capture screenshot")
    page.send.side_effect = [missing, {"data": "YWJj"}]
    assert cdp.Page.screenshot(page) == b"abc"
    page.send.side_effect = [missing, missing]
    with pytest.raises(cdp.CDPError, match="Unable to capture"):
        cdp.Page.screenshot(page)
    page.send.side_effect = [cdp.CDPError("Target crashed")]
    with pytest.raises(cdp.CDPError, match="Target crashed"):
        cdp.Page.screenshot(page)


def test_cdp_evaluate_forwards_timeout():
    page = Mock()
    page.send.return_value = {"result": {"value": False}}
    assert cdp.Page.evaluate(page, "x => x", False, timeout=1.25) is False
    page.send.assert_called_once_with("Runtime.evaluate", {
        "expression": "(x => x)(false)", "returnByValue": True, "awaitPromise": True,
    }, timeout=1.25)


def test_runner_preview_check_and_svg_use_render(monkeypatch, tmp_path):
    launch = Mock(side_effect=RuntimeError("unified launcher"))
    monkeypatch.setattr(render, "launch", launch)
    widget = tmp_path / "widget.html"
    widget.write_text("<body></body>")
    with pytest.raises(RuntimeError, match="unified launcher"):
        runner.WidgetRunner([widget], out_dir=tmp_path)._sync_tabs(None, {})
    with pytest.raises(RuntimeError, match="unified launcher"):
        check.check(str(widget))
    with closing(preview.Previewer()) as worker, pytest.raises(RuntimeError, match="unified launcher"):
        worker.render(str(widget))
    monkeypatch.setattr(media.http.server, "ThreadingHTTPServer", Mock(return_value=Mock(server_address=("127.0.0.1", 1))))
    svg = tmp_path / "widget.svg"
    svg.write_text("<svg/>")
    with pytest.raises(RuntimeError, match="unified launcher"):
        media.load_media(svg)
    assert launch.call_count == 4


def test_live_preview_switches_after_registration_and_deletion(monkeypatch, tmp_path):
    widget = tmp_path / "page.html"
    widget.write_text("<body></body>")
    browsers = [Mock() for _ in range(3)]
    launcher = Mock(side_effect=browsers)
    monkeypatch.setattr(render, "launch", launcher)
    with closing(preview.Previewer()) as worker:
        monkeypatch.setattr(worker, "_shot", lambda browser, *_: browsers.index(browser))
        assert worker.render(str(widget), fresh=True) == 0
        render.register_bridge(URL, "private")
        assert worker.render(str(widget), fresh=True) == 1
        render.register_bridge(URL, "private")
        assert worker.render(str(widget), fresh=True) == 1
        render.clear_bridge()
        assert worker.render(str(widget), fresh=True) == 2
    for browser in browsers:
        browser.close.assert_called_once()


def test_fresh_preview_does_not_reuse_a_completed_request(monkeypatch, tmp_path):
    """The next caller can arrive between result() and the cache callback."""
    callbacks = []

    class DeferredStore(preview.Future):
        def add_done_callback(self, callback):
            callbacks.append(lambda: callback(self))

    widget = tmp_path / "page.html"
    widget.write_text("<body></body>")
    monkeypatch.setattr(preview, "Future", DeferredStore)
    monkeypatch.setattr(render, "launch", Mock())
    with closing(preview.Previewer(cache=tmp_path)) as worker:
        monkeypatch.setattr(worker, "_shot", Mock(side_effect=[b"old", b"new"]))
        assert worker.render(str(widget), fresh=True) == b"old"
        assert worker.render(str(widget), fresh=True) == b"new"
        callbacks[0]()
        assert not list(tmp_path.glob("*.png"))
        callbacks[1]()
        assert worker.render(str(widget)) == b"new"


def test_video_seek_failure_is_reported_and_never_drawn(monkeypatch, tmp_path):
    scripts, page_paths = [], []

    def handler(token, path, html, mime):
        document = html.decode()
        assert f'src="/{token}/media"' in document
        page_paths.append(f"http://127.0.0.1:1/{token}/extract.html")
        scripts.append(document.split("<script>")[1].split("</script>")[0])

    monkeypatch.setattr(media, "_make_media_http_handler", handler)
    monkeypatch.setattr(media.http.server, "ThreadingHTTPServer", Mock(return_value=Mock(server_address=("127.0.0.1", 1))))
    page = Mock()
    page.evaluate.side_effect = [{"duration": 1, "width": 4}, cdp.CDPError("seek timed out")]
    browser = Mock()
    browser.new_page.return_value = page
    monkeypatch.setattr(render, "launch", Mock(return_value=browser))
    with pytest.raises(ValueError, match=r"第 1 帧（0\.250 秒）.*seek timed out"):
        media._extract_video_browser(tmp_path / "video.webm", (4, 4), "contain", 2, 1, 2, 0, 1)
    page.goto.assert_called_once_with(page_paths[0], timeout=20, allow_pending=True)
    assert [call.kwargs["timeout"] for call in page.evaluate.call_args_list] == [20, 15]
    browser.close.assert_called_once()

    if not shutil.which("node"):
        pytest.skip("node is needed to execute the seek regression")
    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
(async () => {
  let draws = 0, time = 0, emitSeeked = false;
  const listeners = new Map();
  const v = {
    readyState: 2, videoWidth: 4, videoHeight: 4,
    get currentTime() { return time; },
    set currentTime(t) {
      assert.ok(listeners.has("seeked"));
      time = t;
      if (emitSeeked) listeners.get("seeked")();
    },
    addEventListener(name, cb) { listeners.set(name, cb); },
    removeEventListener(name, cb) { if (listeners.get(name) === cb) listeners.delete(name); },
  };
  const canvas = { getContext: () => ({ fillRect() {}, drawImage() { draws++; } }), toDataURL: () => "png,A" };
  const window = {};
  vm.runInNewContext(require("node:fs").readFileSync(0, "utf8"), { window,
    document: { getElementById: id => id === "v" ? v : canvas },
    setTimeout: cb => setTimeout(cb, 5), clearTimeout });
  await window.__grab(0, "contain");
  await assert.rejects(window.__grab(1.5, "contain"), /seek timed out at 1.5 s/);
  assert.equal(draws, 1);
  assert.ok(!listeners.has("seeked"));
  v.readyState = 1;
  await assert.rejects(window.__grab(1.5, "contain"), /1.5 s/);
  v.readyState = 2;
  emitSeeked = true;
  await window.__grab(2, "contain");
  assert.equal(draws, 2);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", harness], input=scripts[0], text=True, check=True, timeout=5)
