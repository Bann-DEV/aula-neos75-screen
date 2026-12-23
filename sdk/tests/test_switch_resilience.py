"""Regression tests for page-switch stall and render-bridge crash recovery."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from neos75screen.live import runner
from neos75screen.service.engine import Engine


REPO = Path(__file__).resolve().parents[2]


def test_sender_unexpected_crash_wakes_runner_and_surfaces(monkeypatch, tmp_path: Path) -> None:
    widget = tmp_path / "a.html"
    widget.write_text("<body>ok</body>", encoding="utf-8")

    fake_page = Mock()
    fake_page.evaluate.return_value = 0
    fake_page.screenshot_image.return_value = Image.new("RGB", (480, 360), (10, 20, 30))
    fake_browser = Mock()
    fake_browser.new_page.return_value = fake_page

    monkeypatch.setattr(runner.render, "launch", Mock(return_value=fake_browser))
    monkeypatch.setattr(runner.render, "update_widget", lambda _page, _payload: None)
    class _DummyProvider:
        def start(self):
            return self
        def snapshot(self):
            return {}
        def stop(self):
            return None
        def close(self):
            return None

    monkeypatch.setattr(runner, "SystemProvider", lambda **kw: _DummyProvider())
    monkeypatch.setattr(runner, "MediaProvider", lambda *a, **kw: _DummyProvider())

    logs: list[str] = []
    wrunner = runner.WidgetRunner([widget], out_dir=tmp_path, interval=0.02, log=logs.append)
    monkeypatch.setattr(wrunner, "_show", Mock(side_effect=RuntimeError("boom in sender")))

    with pytest.raises(RuntimeError, match="screen sender stopped.*boom in sender"):
        wrunner.run(seconds=2.0)

    assert any("sender crashed" in line for line in logs)


@pytest.mark.parametrize("turn", [Engine.turn_knob, Engine._step_page], ids=["desktop", "mapper"])
@pytest.mark.parametrize("count", [1, 2])
def test_skip_stock_pages_wakes_hidden_slot(turn, count):
    engine = Engine.__new__(Engine)
    engine.fake = False
    engine._standby_activity = Mock()
    screen = engine._screen = SimpleNamespace(
        capabilities=SimpleNamespace(knob_takeover=True), enter=Mock(), visible=True,
    )
    live = engine._runner = runner.WidgetRunner(["a.html", "b.html"], screen=screen, skip_stock_pages=True)
    live._hidden = True
    live._force.clear()
    for _ in range(count):
        turn(engine, 1)
    assert live._next_index() == (1 if count == 1 else None)
    screen.enter.assert_called_once_with()
    assert not live._hidden and live._force.is_set()
    turn(engine, -1)
    assert live._next_index() == 1
    screen.enter.assert_called_once_with()


def test_render_bridge_handles_stalled_script_and_process_crash() -> None:
    if not shutil.which("node"):
        pytest.skip("node is required to test app/main/render.js")

    script = f"""
const assert = require("node:assert/strict");
const {{ EventEmitter }} = require("node:events");
const {{ startRenderBridge }} = require({str(REPO / "app" / "main" / "render.js")!r});

let lastWin = null;
let captureStarted;
const capturing = new Promise(resolve => {{ captureStarted = resolve; }});
class FakeBrowserWindow extends EventEmitter {{
  constructor() {{
    super();
    this._destroyed = false;
    this.webContents = new EventEmitter();
    this.webContents.session = Object.assign(new EventEmitter(), {{
      webRequest: {{ onBeforeRequest() {{}} }},
      setPermissionRequestHandler() {{}},
      setPermissionCheckHandler() {{}},
      setDevicePermissionHandler() {{}},
      setDisplayMediaRequestHandler() {{}},
    }});
    this.webContents.getFrameRate = () => 60;
    this.webContents.setFrameRate = () => {{}};
    this.webContents.setAudioMuted = () => {{}};
    this.webContents.setWindowOpenHandler = () => {{}};
    this.webContents.loadURL = async () => {{}};
    this.webContents.isDestroyed = () => this._destroyed;
    this.webContents.debugger = Object.assign(new EventEmitter(), {{
      attach() {{}},
      isAttached() {{ return !this._destroyed; }},
      detach() {{}},
      async sendCommand() {{ return {{ result: {{ value: null }} }}; }},
    }});
    this.webContents.capturePage = () => new Promise(() => {{ captureStarted(); }});
    lastWin = this;
  }}
  isDestroyed() {{ return this._destroyed; }}
  destroy() {{
    if (this._destroyed) return;
    this._destroyed = true;
    this.emit("closed");
  }}
}}

(async () => {{
  const bridge = await startRenderBridge({{ BrowserWindow: FakeBrowserWindow, nativeImage: {{}} }});
  try {{
    const headers = {{ "X-Neos75-Render-Token": bridge.token, "Content-Type": "application/json" }};
    const created = await fetch(bridge.url + "/pages", {{
      method: "POST", headers, body: JSON.stringify({{ width: 480, height: 360, scale: 1 }}),
    }});
    assert.equal(created.status, 200);
    const {{ id }} = await created.json();
    const debug = lastWin.webContents.debugger;
    const original = debug.sendCommand;
    debug.sendCommand = () => new Promise(() => {{}});
    const stalled = await fetch(bridge.url + `/pages/${{id}}/evaluate`, {{
      method: "POST", headers, body: JSON.stringify({{ function: "() => 1", timeout: 0.05 }}),
    }});
    assert.equal(stalled.status, 504);
    assert.match((await stalled.json()).error, /页面脚本执行超时/);
    debug.sendCommand = original;
    const pending = fetch(bridge.url + `/pages/${{id}}/screenshot?format=bgra`, {{ headers }});
    await capturing;
    lastWin.webContents.emit("render-process-gone", {{}}, {{ reason: "crashed" }});
    const res = await pending;
    assert.equal(res.status, 500);
    const body = await res.json();
    assert.match(body.error, /渲染进程已崩溃/);
    assert.equal(lastWin.isDestroyed(), true);
    const after = await fetch(bridge.url + `/pages/${{id}}/screenshot?format=bgra`, {{ headers }});
    assert.equal(after.status, 404);
  }} finally {{
    bridge.close();
  }}
}})().catch(err => {{ console.error(err); process.exitCode = 1; }});
"""
    subprocess.run(["node", "-e", script], check=True, timeout=10)
