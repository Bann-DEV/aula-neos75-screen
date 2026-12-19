const test = require("node:test");
const assert = require("node:assert/strict");
const { pickTarget, isPipWindowTitle, createPipCaptureController } = require("../app/main/pip-capture");
const { createRadioAudioController } = require("../app/main/radio-audio");

test("radio stop destroys a loading host and stale callbacks cannot affect a new session", () => {
  const { EventEmitter } = require("node:events");
  const hosts = [];
  class Host extends EventEmitter {
    constructor() {
      super();
      hosts.push(this);
      this.webContents = Object.assign(new EventEmitter(), {
        setAudioMuted() {}, setWindowOpenHandler() {},
        executeJavaScript: async () => { this.started = true; },
      });
    }
    async loadFile() {}
    destroy() { this.dead = true; }
    isDestroyed() { return !!this.dead; }
  }
  const radio = createRadioAudioController({ BrowserWindow: Host });
  const sync = playing => radio.sync({ state: { playing } });
  sync(true);
  sync(false);
  assert.ok(hosts[0].dead);
  sync(true);
  hosts[0].webContents.emit("did-finish-load");
  hosts[0].emit("closed");
  assert.ok(!hosts[1].started);
  hosts[1].webContents.emit("did-finish-load");
  assert.ok(hosts[1].started);
  sync(false);
  assert.ok(hosts[1].dead);
  assert.equal(hosts.length, 2);
});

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
    const spec = { ...require("../examples/storage/plugin.json"), digest: "approved" };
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

test("plugins is a top-level view and releases its list when leaving", () => {
  const read = name => fs.readFileSync(path.join(__dirname, "../app/renderer", name), "utf8");
  const html = read("index.html");
  assert.match(html, /class="nav-item" data-view="plugins"/);
  assert.doesNotMatch(html, /data-settings="plugins"/);
  const script = read("app.js");
  const router = script.slice(script.indexOf("const VIEWS ="), script.indexOf("function connectEvents()"));
  const views = [];
  const saved = [];
  const noop = () => {};
  const context = {
    S: {}, KB_VIEWS: {}, window: {}, macProviderTimer: null, macGrantPollTimer: null,
    localStorage: { setItem: (key, value) => saved.push([key, value]) },
    $$: () => [], $: () => ({ classList: { toggle: noop }, hidePopover: noop }),
    standbyPanel: { close: noop }, closeDrawer: noop, stopRecording: noop,
    syncScreenDiagPolling: noop, renderFirmwareUpgradeChrome: noop, renderFaqView: noop,
    pageServices: { pluginsView: active => views.push(active) },
  };
  require("node:vm").runInNewContext(router + '\nshowView("plugins"); showView("faq");', context);
  assert.deepEqual(saved[0], ["view", "plugins"]);
  assert.deepEqual(views, [true, false]);
});

test("a paired page can also manage a separate data provider", async () => {
  const script = fs.readFileSync(path.join(__dirname, "../app/renderer/page-services.js"), "utf8");
  const element = (_tag, _class, text) => ({
    text, dataset: {}, children: [], classList: { toggle() {} },
    get childElementCount() { return this.children.length; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    querySelector() { return null; },
  });
  const host = element();
  const dep = { page: "dial_main", provider: "clock", state: "ready", required: true };
  const data = { plugins: [
    { id: "dial", dependencies: [dep] },
    { id: "clock", name: "Local clock", host: { state: "stopped", authorized: true } },
  ] };
  const context = {
    S: { base: true }, document: { getElementById: () => host }, el: element, $: () => null,
    api: async (_, route) => route === "/api/plugins" ? data : { links: [] },
  };
  const controller = require("node:vm").runInNewContext(script + "\npageServices", context);
  const widget = { name: dep.page, plugin: "dial", companion: "paired", dependencies: [dep] };
  controller.mount("drawer-service", widget);
  await new Promise(resolve => setImmediate(resolve));
  const [paired, provider] = host.children;
  assert.equal(paired.children[0].children[2].text, "生成配对码");
  assert.equal(provider.children[0].children[0].text, "Local clock");
  controller.mount("drawer-service", widget);
  assert.equal(host.children[0], paired);
  controller.mount("drawer-service", null);
  controller.event({ type: "plugins" });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(host.childElementCount, 0);
  assert.equal(host.hidden, true);
});
