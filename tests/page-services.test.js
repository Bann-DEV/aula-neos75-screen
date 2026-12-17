const test = require("node:test");
const assert = require("node:assert/strict");
const { pickTarget, isPipWindowTitle, createPipCaptureController } = require("../app/main/pip-capture");

test("PiP requires an exact target, never falls back to a different window or display", () => {
  const win = { id: "window:1", name: "Video", kind: "window", is_pip: false };
  const sources = [win, { id: "screen:0", name: "Display", kind: "screen" }];
  const selection = { mode: "window", source_id: win.id, source_name: win.name };
  assert.equal(pickTarget(sources, selection), win);
  assert.equal(pickTarget(sources, { ...selection, source_name: "Old title" }), undefined);
  assert.equal(pickTarget(sources, { ...selection, mode: "screen" }), undefined);
  assert.equal(pickTarget(sources, { mode: "auto_pip" }), undefined);
  assert.equal(isPipWindowTitle("Picture-in-Picture"), true);
  assert.equal(isPipWindowTitle("画中画投屏文档 - 浏览器"), false);
});

test("leaving PiP cancels source enumeration before capture starts", async () => {
  let resolve, opens = 0;
  const pending = new Promise(r => { resolve = r; });
  const pip = createPipCaptureController({
    BrowserWindow: class { constructor() { opens++; } },
    desktopCapturer: { getSources: () => pending },
    request: async () => {},
  });
  pip.sync({}, { enabled: true, want_capture: true, capture_id: "1", mode: "auto_pip" });
  pip.sync({}, { enabled: true, want_capture: false });
  resolve([{ id: "window:1", name: "画中画" }]);
  await new Promise(r => setImmediate(r));
  assert.equal(opens, 0);
});
