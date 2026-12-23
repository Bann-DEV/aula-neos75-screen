"""Regression tests for page-switch stall and render-bridge crash recovery."""
from __future__ import annotations

import shutil
import subprocess
import threading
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


def test_skip_stock_pages_turn_knob_wakes_hidden_slot(tmp_path: Path) -> None:
    engine = Engine.__new__(Engine)
    engine.fake = False
    entered: list[bool] = []
    repainted: list[bool] = []
    steps: list[int] = []
    standby_hits: list[bool] = []

    engine._screen = SimpleNamespace(enter=lambda: entered.append(True))
    engine._runner = SimpleNamespace(
        skip_stock_pages=True,
        _hidden=True,
        request_repaint=lambda: repainted.append(True),
        step_page=steps.append,
    )
    engine._standby_activity = lambda: standby_hits.append(True)

    engine.turn_knob(1)

    assert standby_hits == [True]
    assert entered == [True]
    assert engine._runner._hidden is False
    assert repainted == [True]
    assert steps == [1]


def test_render_bridge_fails_fast_on_render_process_gone() -> None:
    if not shutil.which("node"):
        pytest.skip("node is required to test app/main/render.js")

    script = f"""
const assert = require("node:assert/strict");
const {{ EventEmitter }} = require("node:events");
const {{ startRenderBridge }} = require({str(REPO / "app" / "main" / "render.js")!r});

let lastWin = null;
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
    this.webContents.capturePage = () => new Promise(() => {{}});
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
    const pending = fetch(bridge.url + `/pages/${{id}}/screenshot?format=bgra`, {{ headers }});
    await new Promise(r => setTimeout(r, 40));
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
