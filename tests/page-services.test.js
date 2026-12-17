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

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { confirmPlugin } = require("../app/main/plugin-consent");

for (const [response, action] of [[0, "run"], [1, "install"], [2, "cancel"]]) {
  test("native plugin consent: " + action, async t => {
    const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "neos-consent-"));
    t.after(() => fs.rmSync(dataDir, { recursive: true, force: true }));
    const calls = [];
    const spec = { ...require("../examples/storage/neos75.json"), digest: "approved" };
    const result = await confirmPlugin({ folder: "/test" }, {
      dataDir,
      prompt: async options => {
        assert.equal(options.defaultId, options.cancelId);
        assert.match(options.detail, /disk\.py/);
        assert.match(options.detail, /系统用户权限/);
        return { response };
      },
      post: async (route, body) => {
        calls.push(route.split("/").pop());
        if (route.endsWith("inspect")) return spec;
        if (route.endsWith("install")) assert.equal(body.digest, spec.digest);
        if (route.endsWith("authorize")) {
          const file = path.join(dataDir, "state", ".consent-" + body.ticket);
          const receipt = JSON.parse(fs.readFileSync(file, "utf8"));
          assert.equal(receipt.digest, spec.digest);
          assert.equal(receipt.id, spec.id);
        }
        return {};
      },
    });
    assert.equal("ticket" in result, false);
    assert.deepEqual(calls, ["inspect", "install", "authorize"].slice(0, 3 - response));
    if (response === 0) assert.deepEqual(fs.readdirSync(path.join(dataDir, "state")), []);
  });
}
