"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { execFileSync } = require("node:child_process");
const { createDarwinAdapter } = require("../app/main/platform/darwin");
const { createMacGuideController, resolveAppBundlePath } = require("../app/main/mac-guide");
const { loadMain } = require("./main-harness");

const root = path.resolve(__dirname, "..");
const read = file => fs.readFileSync(path.join(root, file), "utf8");
const probe = {
  platform: "darwin", macos_version: "14.2.1", arch: "arm64", core_audio_tap_supported: true, knob_helper: true,
  permissions: { accessibility: false, input_monitoring: true, post_events: false, audio_capture: "prompt_on_use" },
  sensors: { thermal_state: "nominal" },
};

test("probe uses only capabilities, both helper locations, and handles failed or malformed replies", async () => {
  const calls = [];
  let reply = JSON.stringify(probe), error = null;
  const adapter = createDarwinAdapter({ app: { isPackaged: false }, execFile(file, args, opts, cb) {
    calls.push([file, args, opts.timeout]);
    setImmediate(cb, error, reply);
  } });
  const paths = { packaged: false, repo: "/repo", resourcesPath: "/bundle" };
  for (const packaged of [false, true]) {
    const result = await adapter.platformCapabilities({ ...paths, packaged });
    assert.deepEqual(result, { platform: "darwin", helperReady: true, arch: "arm64", macosVersion: "14.2.1",
      coreAudioTapSupported: true, knobHelper: true, permissions: probe.permissions, sensors: probe.sensors });
  }
  assert.deepEqual(calls, [
    [path.join("/repo", "native/macos/build/Neos75Helper"), ["capabilities"], 3000],
    [path.join("/bundle", "helpers/Neos75Helper"), ["capabilities"], 3000],
  ]);
  for (const failure of ["ENOENT", "ETIMEDOUT", null]) {
    error = failure && new Error(failure);
    reply = "{";
    const result = await adapter.platformCapabilities(paths);
    assert.equal(result.platform, "darwin");
    assert.equal(result.helperReady, false);
    assert.ok(result.error);
  }
});

test("privacy links only open the four named macOS panes", async () => {
  const urls = [];
  const adapter = createDarwinAdapter({ app: { isPackaged: false }, shell: { openExternal: async url => urls.push(url) } });
  const anchors = { accessibility: "Privacy_Accessibility", input_monitoring: "Privacy_ListenEvent",
    audio_capture: "Privacy_AudioCapture", automation: "Privacy_Automation" };
  for (const pane of Object.keys(anchors)) assert.ok((await adapter.openSystemSettings(pane)).ok);
  for (const pane of ["https://example.org", "__proto__", "constructor", {}, null])
    assert.equal((await adapter.openSystemSettings(pane)).ok, false);
  assert.deepEqual(urls, Object.values(anchors).map(anchor => "x-apple.systempreferences:com.apple.preference.security?" + anchor));
});

test("requestSystemPermission prompts natively, registers the app, and enforces the allow-list", async () => {
  const urls = [], helperCalls = [], axPrompts = [];
  const adapter = createDarwinAdapter({
    app: { isPackaged: true },
    shell: { openExternal: async url => urls.push(url) },
    systemPreferences: { isTrustedAccessibilityClient: prompt => { axPrompts.push(prompt); return false; } },
    execFile(file, args, _opts, cb) {
      helperCalls.push([file, args]);
      setImmediate(cb, null, JSON.stringify({ ok: true, pane: args[1], granted: false, prompted: true }));
    },
  });
  const paths = { repo: "/repo", resourcesPath: "/bundle", packaged: true };
  assert.equal((await adapter.requestSystemPermission("https://evil.test", paths)).ok, false);
  const axRes = await adapter.requestSystemPermission("accessibility", paths);
  assert.deepEqual(axRes, { ok: true, granted: false, openedSettings: true });
  assert.deepEqual(axPrompts, [true]);
  const imRes = await adapter.requestSystemPermission("input_monitoring", paths);
  assert.deepEqual(imRes, { ok: true, granted: false, openedSettings: true });
  assert.deepEqual(helperCalls, [
    [path.join("/bundle", "helpers/Neos75Helper"), ["request-permission", "accessibility"]],
    [path.join("/bundle", "helpers/Neos75Helper"), ["request-permission", "input_monitoring"]],
  ]);
  assert.deepEqual(urls, [
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
  ]);
});

test("an Accessibility grant in the main process still needs a helper grant", async () => {
  const adapter = createDarwinAdapter({
    app: { isPackaged: true },
    systemPreferences: { isTrustedAccessibilityClient: () => true },
    execFile: (_file, _args, _opts, cb) => cb(new Error("helper timed out")),
    shell: { openExternal: async () => {} },
  });
  const paths = { repo: "/repo", resourcesPath: "/bundle", packaged: true };
  assert.deepEqual(await adapter.requestSystemPermission("accessibility", paths),
    { ok: true, granted: false, openedSettings: true });
});

test("preload delegates and main authorizes the calling frame for all permission IPC methods", async t => {
  const h = loadMain();
  t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
  const frame = h.fakeWin.webContents.mainFrame;
  h.context.testWindow = h.fakeWin;
  vm.runInContext("win = testWindow", h.context);
  let bridge, senderFrame = {};
  vm.runInNewContext(read("app/preload.js"), { process: { platform: "win32" }, require: () => ({
    contextBridge: { exposeInMainWorld: (_, value) => { bridge = value; } },
    ipcRenderer: {
      invoke: (ch, ...args) => h.handlers.get(ch)({ senderFrame }, ...args),
      on() {},
    },
  }) });
  assert.match((await bridge.platformCapabilities()).error, /未授权/);
  assert.match((await bridge.openSystemSettings("automation")).error, /未授权/);
  assert.match((await bridge.requestSystemPermission("accessibility")).error, /未授权/);
  assert.match((await bridge.openPermissionGuide("accessibility")).error, /未授权/);
  senderFrame = frame;
  assert.deepEqual(await bridge.platformCapabilities(), { platform: "win32", helperReady: true });
  assert.equal((await bridge.openSystemSettings("automation")).error, "仅 macOS 支持打开系统隐私设置");
  assert.equal((await bridge.requestSystemPermission("accessibility")).error, "仅 macOS 支持请求系统隐私授权");
  assert.equal((await bridge.openPermissionGuide("accessibility")).error, "仅支持 macOS");
});

test("macOS floating guide resolves .app bundle, starts native drag, and closes when granted", async t => {
  assert.equal(
    resolveAppBundlePath("/Applications/Neos75Screen.app/Contents/MacOS/Neos75Screen", true, p => p === "/Applications/Neos75Screen.app"),
    "/Applications/Neos75Screen.app",
  );
  assert.equal(resolveAppBundlePath("/tmp/electron", false, () => false), null);

  const handlers = new Map();
  const listeners = new Map();
  const drags = [];
  const pushed = [];
  const updated = [];
  let createdWin = null;
  let axGranted = false;
  let pendingProbe;

  class FakeBrowserWindow {
    constructor(opts) {
      this.opts = opts;
      this.destroyed = false;
      this.visible = false;
      this.events = new Map();
      this.webContents = {
        mainFrame: { id: 1 },
        send: (ch, payload) => pushed.push([ch, payload]),
        startDrag: optsDrag => drags.push(optsDrag),
      };
      createdWin = this;
    }
    setAlwaysOnTop() {}
    setVisibleOnAllWorkspaces() {}
    getSize() { return [356, 486]; }
    setPosition() {}
    isDestroyed() { return this.destroyed; }
    isVisible() { return this.visible; }
    showInactive() { this.visible = true; }
    setBackgroundColor() {}
    on(evt, cb) { this.events.set(evt, cb); }
    once(evt, cb) { this.events.set(evt, cb); }
    async loadFile() { this.events.get("ready-to-show")?.(); }
    close() { this.destroyed = true; this.events.get("closed")?.(); }
  }

  const fakeIcon = {
    isEmpty: () => false,
    resize: () => fakeIcon,
    toDataURL: () => "data:image/png;base64,AA==",
  };
  const temp = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "neos75-guide-"));
  t.after(() => fs.rmSync(temp, { recursive: true, force: true }));
  const fakeAppBundle = path.join(temp, "Neos75Screen.app");
  fs.mkdirSync(fakeAppBundle);
  const iconCalls = [];
  let fileIconCalls = 0;
  const controller = createMacGuideController({
    BrowserWindow: FakeBrowserWindow,
    ipcMain: {
      handle: (ch, fn) => handlers.set(ch, fn),
      on: (ch, fn) => listeners.set(ch, fn),
    },
    screen: {
      getCursorScreenPoint: () => ({ x: 100, y: 100 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }),
    },
    app: {
      isPackaged: true,
      getFileIcon: async () => { fileIconCalls++; return fakeIcon; },
      relaunch() {},
      quit() {},
    },
    nativeImage: { createFromPath: file => { iconCalls.push(file); return fakeIcon; } },
    shell: { showItemInFolder() {} },
    platform: {
      requestSystemPermission: async () => ({ ok: true, granted: axGranted, openedSettings: !axGranted }),
      platformCapabilities: async () => pendingProbe || ({
        platform: "darwin",
        helperReady: true,
        mainAccessibility: axGranted,
        permissions: { accessibility: axGranted, input_monitoring: false },
      }),
      openSystemSettings: async () => ({ ok: true }),
    },
    appDir: path.join(root, "app"),
    execPath: path.join(fakeAppBundle, "Contents", "MacOS", "Neos75Screen"),
    getPaths: () => ({ repo: root, resourcesPath: root, packaged: false }),
    getTheme: () => ({ id: "hades", bg: "#08090b" }),
    onPermissionsUpdated: p => updated.push(p),
  });

  t.mock.timers.enable({ apis: ["setInterval", "setTimeout"] });
  t.after(() => controller.close());
  assert.equal((await controller.open("https://evil.test")).ok, false);
  const openRes = await controller.open("accessibility");
  assert.deepEqual(openRes, { ok: true, granted: false, openedSettings: true, guideOpened: true });
  assert.ok(createdWin && createdWin.visible);
  assert.equal(updated.length, 1);

  // Unauthorized sender rejected
  assert.equal(await handlers.get("mac-guide:state")({ sender: {}, senderFrame: {} }), null);
  const state = await handlers.get("mac-guide:state")({
    sender: createdWin.webContents,
    senderFrame: createdWin.webContents.mainFrame,
  });
  assert.equal(state.pane, "accessibility");
  assert.equal(state.granted, false);
  assert.equal(state.theme, "hades");

  assert.equal(fileIconCalls, 0, "the native large file-icon request traps on macOS");
  assert.deepEqual(iconCalls, [path.join(root, "app", "assets", "ring.png")]);
  assert.ok(state.canDrag);
  const event = { sender: createdWin.webContents, senderFrame: createdWin.webContents.mainFrame };
  listeners.get("mac-guide:start-drag")(event);
  assert.deepEqual(drags, [{ file: fakeAppBundle, icon: fakeIcon }]);
  const preload = path.basename(createdWin.opts.webPreferences.preload);
  assert.ok(require("../app/package.json").build.files.includes(preload));

  // Already granted skips opening the guide
  axGranted = true;
  const grantedRes = await controller.open("accessibility");
  assert.deepEqual(grantedRes, { ok: true, granted: true, openedSettings: false, guideOpened: false });
  assert.equal(createdWin.isDestroyed(), true);

  axGranted = false;
  // Close while the native probe is in flight.
  await controller.open("input_monitoring");
  let finishProbe;
  pendingProbe = new Promise(resolve => { finishProbe = resolve; });
  t.mock.timers.tick(1200);
  controller.close();
  const count = updated.length;
  finishProbe({ helperReady: true, permissions: { input_monitoring: true } });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(updated.length, count);
  pendingProbe = null;
  await controller.open("audio_capture");
  t.mock.timers.tick(5000);
  assert.equal(createdWin.isDestroyed(), false);
  controller.close();
});

test("macOS guide surfaces stale-after-drag warning and clears it once permission is granted", async t => {
  const handlers = new Map();
  const listeners = new Map();
  const pushed = [];
  const grantedPanes = [];
  let createdWin = null;
  let imGranted = false;

  class FakeBrowserWindow {
    constructor() {
      this.destroyed = false;
      this.visible = false;
      this.events = new Map();
      this.webContents = {
        mainFrame: { id: 1 },
        send: (ch, payload) => pushed.push([ch, payload]),
        startDrag() {},
      };
      createdWin = this;
    }
    setAlwaysOnTop() {}
    setVisibleOnAllWorkspaces() {}
    getSize() { return [356, 592]; }
    setPosition() {}
    isDestroyed() { return this.destroyed; }
    isVisible() { return this.visible; }
    showInactive() { this.visible = true; }
    setBackgroundColor() {}
    on(evt, cb) { this.events.set(evt, cb); }
    once(evt, cb) { this.events.set(evt, cb); }
    async loadFile() { this.events.get("ready-to-show")?.(); }
    close() { this.destroyed = true; this.events.get("closed")?.(); }
  }

  const fakeIcon = { isEmpty: () => false, resize: () => fakeIcon };
  const temp = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "neos75-stale-"));
  t.after(() => fs.rmSync(temp, { recursive: true, force: true }));
  const fakeAppBundle = path.join(temp, "Neos75Screen.app");
  fs.mkdirSync(fakeAppBundle);

  const controller = createMacGuideController({
    BrowserWindow: FakeBrowserWindow,
    ipcMain: { handle: (ch, fn) => handlers.set(ch, fn), on: (ch, fn) => listeners.set(ch, fn) },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }),
    },
    app: { isPackaged: true, relaunch() {}, quit() {} },
    nativeImage: { createFromPath: () => fakeIcon },
    shell: { showItemInFolder() {} },
    platform: {
      requestSystemPermission: async () => ({ ok: true, granted: imGranted, openedSettings: !imGranted }),
      platformCapabilities: async () => ({
        platform: "darwin",
        helperReady: true,
        permissions: { accessibility: false, input_monitoring: imGranted },
      }),
      openSystemSettings: async () => ({ ok: true }),
    },
    appDir: path.join(root, "app"),
    execPath: path.join(fakeAppBundle, "Contents", "MacOS", "Neos75Screen"),
    getPaths: () => ({ repo: root, resourcesPath: root, packaged: false }),
    getTheme: () => ({ id: "hades", bg: "#08090b" }),
    onGranted: pane => grantedPanes.push(pane),
  });

  t.mock.timers.enable({ apis: ["setInterval", "setTimeout"] });
  t.after(() => controller.close());

  await controller.open("input_monitoring");
  const event = { sender: createdWin.webContents, senderFrame: createdWin.webContents.mainFrame };
  listeners.get("mac-guide:start-drag")(event);
  assert.equal(pushed.at(-1)[1].staleAfterDrag, false);

  // Dragging over a stale post-update entry does not change TCC; after the grace window, warn the user.
  t.mock.timers.tick(2600);
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pushed.at(-1)[1].staleAfterDrag, true);

  // Once the user removes "-" and re-adds, polling clears the warning, invokes onGranted, and auto-closes.
  imGranted = true;
  t.mock.timers.tick(1200);
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pushed.at(-1)[1].granted, true);
  assert.equal(pushed.at(-1)[1].staleAfterDrag, false);
  assert.deepEqual(grantedPanes, ["input_monitoring"]);
  t.mock.timers.tick(1800);
  assert.equal(createdWin.isDestroyed(), true);
});

test("mac-guide renderer explains post-update removal and renders stale-after-drag warning", () => {
  const nodes = new Map();
  const makeNode = id => {
    const el = new Element("div");
    el.id = id;
    el.addEventListener = () => {};
    el.setAttribute = (k, v) => { el[k] = v; };
    nodes.set(id, el);
    return el;
  };
  for (const id of [
    "g-title", "g-desc", "g-pane-path", "g-steps", "g-alt", "g-alt-desc", "g-alt-enable",
    "g-drag-card", "g-drag-title", "g-drag-sub", "g-reveal", "g-status", "g-status-text",
    "g-relaunch", "g-done", "g-close", "g-open-settings",
  ]) makeNode(id);
  const meta = { setAttribute() {} };
  let onStateCb = null;
  const ctx = vm.createContext({
    document: {
      documentElement: { dataset: {} },
      createElement: tag => new Element(tag),
      getElementById: id => nodes.get(id) || null,
      querySelector: sel => sel === 'meta[name="color-scheme"]' ? meta : null,
    },
    window: {
      neosGuide: {
        onState: cb => { onStateCb = cb; },
        getState: () => new Promise(() => {}),
      },
    },
  });
  vm.runInContext(read("app/renderer/mac-guide.js"), ctx);
  for (const pane of ["accessibility", "input_monitoring", "audio_capture"]) {
    onStateCb({ pane, theme: "hades", appName: "Neos75 屏幕", bundlePath: "/Applications/Neos75Screen.app",
      canDrag: true, granted: false, mismatch: false, staleAfterDrag: false, probe: null, systemMedia: null });
    assert.match(nodes.get("g-steps").text, /「-」移除/);
  }
  onStateCb({ pane: "input_monitoring", theme: "hades", appName: "Neos75 屏幕", bundlePath: "/Applications/Neos75Screen.app",
    canDrag: true, granted: false, mismatch: false, staleAfterDrag: true, probe: null, systemMedia: null });
  assert.ok(nodes.get("g-status").classList.contains("warn"));
  assert.match(nodes.get("g-status-text").textContent, /拖入后仍未生效.*「-」移除/);
  assert.ok(nodes.get("g-relaunch").classList.contains("hidden"));
});

test("refreshMacPermissions retries denied audio only on explicit user refresh", async () => {
  const { context, run } = renderer("darwin");
  const panel = new Element("section");
  const refreshBtn = new Element("button");
  const extra = new Element("div");
  const origQs = context.document.querySelector;
  context.document.querySelector = sel => {
    if (sel === "#s-mac-panel") return panel;
    if (sel === "#s-mac-refresh") return refreshBtn;
    if (sel === "#s-mac-extra") return extra;
    return origQs(sel);
  };
  const apiCalls = [];
  context.window.neos.platformCapabilities = async () => ({
    platform: "darwin",
    helperReady: true,
    coreAudioTapSupported: true,
    knobHelper: true,
    permissions: { accessibility: false, input_monitoring: true, post_events: false, audio_capture: "prompt_on_use" },
  });
  context.setTimeout = () => 0;
  context.api = async (method, route, body) => {
    apiCalls.push([method, route, body === undefined ? undefined : JSON.parse(JSON.stringify(body))]);
    if (route === "/api/status") return { providers: { audio: { state: "permission_denied" }, media: { state: "idle" } } };
    if (route === "/api/media/system") return { installed: false };
    return { ok: true };
  };
  run('S.base = "http://127.0.0.1:47575"; S.view = "settings"; S.status = { providers: { audio: { state: "permission_denied" } } };');

  // Passive refresh (e.g. switching to Settings or window focus) must NOT trigger an audio prompt.
  await run("refreshMacPermissions()");
  assert.equal(apiCalls.some(([m, r]) => m === "POST" && r === "/api/permissions/refresh"), false);

  // Explicit click on "刷新状态" retries denied audio and granted knobs.
  apiCalls.length = 0;
  await run("refreshMacPermissions({ retryDenied: true })");
  assert.deepEqual(
    apiCalls.filter(([m, r]) => m === "POST" && r === "/api/permissions/refresh"),
    [
      ["POST", "/api/permissions/refresh", { pane: "audio_capture" }],
      ["POST", "/api/permissions/refresh", { pane: "input_monitoring" }],
    ],
  );
});

test("main process notifies service once when a macOS permission transitions from denied to granted", async t => {
  const h = loadMain({ platform: "darwin" });
  t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
  const requests = [];
  vm.runInContext('service = { port: 47575, token: "tok" }', h.context);
  h.context.request = async (port, method, route, token, body) => {
    requests.push([port, method, route, token, JSON.parse(JSON.stringify(body))]);
    return { ok: true };
  };
  const sync = h.context.syncMacPermissionTransitions;
  // Initial denied state records baseline without calling refresh.
  sync({ platform: "darwin", helperReady: true, mainAccessibility: false,
    permissions: { accessibility: false, input_monitoring: false } });
  assert.deepEqual(requests, []);

  // Transitioning input_monitoring false -> true refreshes the running service once.
  sync({ platform: "darwin", helperReady: true, mainAccessibility: false,
    permissions: { accessibility: false, input_monitoring: true } });
  assert.deepEqual(requests, [[47575, "POST", "/api/permissions/refresh", "tok", { pane: "input_monitoring" }]]);

  // Repeated true probes do not spam the service.
  sync({ platform: "darwin", helperReady: true, mainAccessibility: false,
    permissions: { accessibility: false, input_monitoring: true } });
  assert.equal(requests.length, 1);

  // Accessibility grant only triggers when both helper and mainAccessibility succeed.
  sync({ platform: "darwin", helperReady: true, mainAccessibility: false,
    permissions: { accessibility: true, input_monitoring: true } });
  assert.equal(requests.length, 1);
  sync({ platform: "darwin", helperReady: true, mainAccessibility: true,
    permissions: { accessibility: true, input_monitoring: true } });
  assert.deepEqual(requests.at(-1), [47575, "POST", "/api/permissions/refresh", "tok", { pane: "accessibility" }]);
});

// The renderer uses only these DOM operations for the cards. Run the actual event handlers in a VM.
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.textContent = ""; this.classes = new Set();
    this.classList = {
      add: (...c) => c.forEach(x => this.classes.add(x)),
      remove: (...c) => c.forEach(x => this.classes.delete(x)),
      toggle: (c, force) => {
        const on = force === undefined ? !this.classes.has(c) : Boolean(force);
        if (on) this.classes.add(c); else this.classes.delete(c);
        return on;
      },
      contains: c => this.classes.has(c),
    };
  }
  get className() { return [...this.classes].join(" "); }
  set className(value) { this.classes = new Set(String(value || "").split(/\s+/).filter(Boolean)); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  focus() {}
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(key, value) { this[key] = value; }
  *nodes() {
    yield this;
    for (const child of this.children) if (child instanceof Element) yield* child.nodes();
  }
  get text() { return this.textContent + this.children.map(child => child.text ?? child).join(" "); }
  querySelector(selector) { return this.children.find(child => selector === `[data-pane="${child.dataset.pane}"]`); }
  querySelectorAll(selector) {
    return [...this.nodes()].filter(e => selector.startsWith(".") ? e.classes.has(selector.slice(1)) : e.tag === selector);
  }
}

function renderer(platform) {
  const list = new Element("div");
  const panel = new Element("section");
  const hintBar = new Element("div");
  const context = vm.createContext({
    requestAnimationFrame() {},
    document: { documentElement: { dataset: {} }, createElement: tag => new Element(tag),
      createElementNS: (_ns, tag) => new Element(tag),
      querySelector: selector => selector === "#s-mac-perms" ? list : selector === "#s-mac-panel" ? panel
        : selector === "#mac-screen-hint" ? hintBar : null },
    window: { matchMedia: () => ({}), neos: { platform, info: () => new Promise(() => {}) } },
    structuredClone,
  });
  for (const name of ["troubleshoot", "keyboard", "app"]) vm.runInContext(read(`app/renderer/${name}.js`), context);
  const run = code => vm.runInContext(code, context);
  return { run, context, kb: run("KB"), list, panel, hintBar };
}

function firmwareRenderer() {
  const { context, run, kb } = renderer("win32");
  const nodes = new Map();
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element("div"));
    return nodes.get(selector);
  };
  context.document.querySelector = get;
  const state = run("S");
  return { context, run, state, kb, get };
}

test("a replaced normal screen driver blocks writes and offers recovery even with the runner stopped", () => {
  const { run, state, get } = firmwareRenderer();
  state.status = { service: {}, device: { state: "idle" }, runner: { state: "stopped" } };
  state.fwProbe = { platform: "win32", supported: true, screen_driver_mismatch: "WinUSB", supports_backup_free_restore: true };
  run("renderFirmwareView()");
  assert.match(get("#fw-state-desc").text, /一键救砖/);
  assert.equal(get("#fw-btn-restore").disabled, false);
  assert.equal(get("#fw-btn-driver-help").classes.has("hidden"), false);
  for (const id of ["patch", "version", "continue", "verify"]) {
    assert.equal(get("#fw-btn-" + id).disabled, true);
  }
  state.fwProbe.screen_driver_mismatch = null;
  run("renderFirmwareView()");
  assert.equal(get("#fw-btn-driver-help").classes.has("hidden"), true);
  assert.equal(get("#fw-btn-patch").disabled, false);
});

test("firmware view separates a wired keyboard from a missing or driverless screen", () => {
  const { run, state, kb, get } = firmwareRenderer();
  state.status = { service: {}, device: { state: "absent" } };
  state.fwProbe = { platform: "win32", supported: true };
  kb.state = { connection: "wired" };
  run("renderFirmwareView()");
  assert.doesNotMatch(get("#fw-hero-title").text, /数据线/);
  assert.ok(get("#fw-btn-patch").classes.has("hidden"));
  state.fwJob = { step: 3, logs: [], result: { type: "error", code: "DFU_TIMEOUT", message: "超时" } };
  run("renderFirmwareView()");
  assert.match(get("#fw-result").text, /白屏/);
  assert.doesNotMatch(get("#fw-result").text, /查看原厂备份/);
  state.fwProbe.dfu_present = true;
  state.fwProbe.dfu_problem = 28;
  run("renderFirmwareView()");
  assert.match(get("#fw-state-desc").text, /WinUSB/);
  assert.ok(get("#fw-btn-patch").classes.has("hidden"));
  assert.equal(get("#fw-btn-continue").disabled, false);
  assert.equal(get("#fw-btn-verify").disabled, false);
  state.fwProbe.dfu_problem = 43;
  run("renderFirmwareView()");
  assert.doesNotMatch(get("#fw-state-desc").text, /WinUSB/);
  assert.ok(get("#fw-btn-patch").classes.has("hidden"));
  assert.equal(get("#fw-btn-continue").disabled, true);
  assert.equal(get("#fw-btn-version").disabled, true);
  assert.equal(get("#fw-btn-verify").disabled, false);
});

test("HID and DFU conflict blocks every action, rechecks once and ignores historical success", async () => {
  const { context, run, state, get } = firmwareRenderer();
  const timers = [];
  context.setTimeout = fn => timers.push(fn);
  const starts = [];
  context.window.neos.firmwareStart = opts => starts.push(opts);
  state.view = "firmware";
  state.status = { service: {}, device: { state: "connected", realtime: true,
    capabilities: { patch_version: 6, flags: 255, flags2: 0x43f } } };
  const probe = { supported: true, platform: "win32", supports_backup_free_restore: true, dfu_present: true,
    state: { active: false, logs: ["previous write"], lastResult: { type: "done", mode: "patch", summary: "先前的回读结果" } } };
  context.window.neos.firmwareStatus = async () => ({ ...probe });
  run("api = async () => S.status; renderStatus = () => renderFirmwareUpgradeChrome()");
  await run("refreshFirmwareStatus()");
  run("renderFirmwareView()");
  assert.equal(timers.length, 1);
  assert.match(get("#fw-hero-title").text, /不一致/);
  assert.ok(get("#fw-result").classes.has("hidden"));
  assert.doesNotMatch(get("#fw-env-facts").text, /实时补丁/);
  assert.match(get("#fw-log").text, /previous write\n先前的回读结果/);
  for (const action of ["patch", "restore", "verify", "version", "continue"]) assert.equal(get("#fw-btn-" + action).disabled, true);
  await run('Promise.all([startFirmware("patch"), startFirmware("patch", { force: true }), startFirmware("restore")])');
  assert.deepEqual(starts, []);
  timers.shift()();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(timers.length, 0, "no polling loop during persistent conflicts");
  probe.dfu_present = false;
  await run("refreshFirmwareStatus()");
  assert.equal(get("#fw-hero-title").text, "已是最新版本");
  assert.ok(get("#fw-result").classes.has("hidden"));
  assert.equal(get("#fw-btn-patch").disabled, true);
  state.status.device = { state: "absent" };
  probe.dfu_present = true;
  await run("refreshFirmwareStatus()");
  assert.match(get("#fw-hero-title").text, /升级模式/);
  assert.match(get("#fw-state-desc").text, /请勿反复刷写.*3 分钟.*2 分钟/);
  assert.equal(get("#fw-btn-restore").disabled, false);
  assert.equal(get("#fw-btn-patch").disabled, true);
  assert.equal(get("#fw-btn-continue").disabled, false);
  assert.equal(get("#fw-btn-verify").disabled, false);
  assert.equal(get("#fw-btn-version").disabled, false);
  assert.ok(get("#fw-result").classes.has("hidden"));
});

test("a stale DFU action cannot put a newly booted screen back into DFU", async () => {
  for (const target of ["continue", "restore", 3, 4, 5, 6]) {
    const manual = typeof target === "number";
    const cmd = manual ? `startFirmware("patch", {targetVersion:${target}})` : target === "restore"
      ? 'startFirmware("restore")' : 'startFirmware("patch", {continueDfu:true})';
    const { context, run, state, get } = firmwareRenderer();
    const starts = [];
    state.view = "firmware";
    state.status = { service: {}, device: { state: "absent" } };
    const dfu = { supported: true, supports_backup_free_restore: true, dfu_present: true };
    context.window.neos.firmwareStatus = async () => ({ ...dfu, dfu_present: false });
    context.window.neos.firmwareStart = async opts => { starts.push(opts); return { ok: true }; };
    state.fwProbe = dfu;
    run('api = async () => ({device:{state:"connected", realtime:false}}); renderStatus = () => {}; renderFirmwareView()');
    if (manual) {
      get("#fw-version").value = String(target);
      run("renderFirmwareView()");
    }
    await run(cmd);
    assert.equal(get("#fw-hero-title").text, "启用实时屏幕");
    assert.deepEqual(starts, []);
    state.fwProbe = dfu;
    state.status.device = { state: "absent" };
    context.window.neos.firmwareStatus = async () => dfu;
    run('api = async () => S.status; renderFirmwareView()');
    await run(cmd);
    assert.equal(starts.length, 1);
    assert.equal(starts[0].expectDfu, true);
    assert.equal(starts[0].force, manual ? true : undefined);
    assert.equal(starts[0].targetVersion, manual ? target : undefined);
  }
});

test("late DFU probe and awaiting_boot cannot turn into a successful write", async () => {
  const { context, run, state, get } = firmwareRenderer();
  const probes = [], toasts = [];
  context.toast = msg => toasts.push(msg);
  context.window.neos.firmwareStatus = () => new Promise(resolve => probes.push(resolve));
  state.status = { service: {}, device: { state: "absent" } };
  run("api = async () => S.status; renderStatus = () => {}");
  const older = run("refreshFirmwareStatus()");
  const newer = run("refreshFirmwareStatus()");
  probes[1]({ supported: true, dfu_present: false });
  await newer;
  probes[0]({ supported: true, dfu_present: true });
  await older;
  assert.equal(state.fwProbe.dfu_present, false);
  run('handleFirmwareEvent({type:"done", mode:"awaiting_boot", summary:"等待自动启动"})');
  assert.deepEqual(toasts, ["请保持供电，等待屏幕启动。"]);
  const waitingProbe = { supported: true, supports_backup_free_restore: true, dfu_present: true,
    state: { active: false, logs: [], lastResult: { type: "done", mode: "awaiting_boot", summary: "等待自动启动" } } };
  probes[2](waitingProbe);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(get("#fw-hero-title").text, /等待屏幕正常启动/);
  assert.match(get("#fw-state-desc").text, /未重复写入/);
  assert.equal(get("#fw-btn-patch").disabled, true);
  assert.equal(get("#fw-btn-restore").disabled, false);
  assert.doesNotMatch(get("#fw-result").text, /已更新/);
  const check = run("refreshFirmwareStatus()");
  probes[3]({ ...waitingProbe, dfu_present: false });
  await check;
  assert.doesNotMatch(get("#fw-hero-title").text, /等待屏幕正常启动/);
  assert.match(get("#fw-log").text, /等待自动启动/);
  state.status.device = { state: "connected", realtime: false };
  run("renderFirmwareView()");
  assert.ok(get("#fw-result").classes.has("hidden"));
  assert.equal(get("#fw-hero-title").text, "启用实时屏幕");
});

test("firmware restart and trial progress remain protected across a renderer reload", () => {
  const { run, state, get } = firmwareRenderer();
  run("renderStatus = () => {}");
  state.fwProbe = { supported: true, supports_backup_free_restore: true };
  for (const [phase, seconds, title] of [["boot", 20, "等待屏幕重启"], ["trial", 65, "验证屏幕稳定运行"],
    ["reconnect", 190, "等待屏幕自动重连"], ["display", 35, "等待屏幕确认当前画面"]]) {
    state.fwJob = null;
    run(`handleFirmwareEvent({type:"progress", phase:"${phase}", percent:10, detail:"还需约 ${seconds} 秒"})`);
    assert.equal(get("#fw-job-title").text, title);
    assert.equal(get("#fw-progress-text").text, `还需约 ${seconds} 秒`);
    for (const action of ["patch", "restore", "cancel", "refresh", "verify", "continue", "version"]) {
      assert.equal(get("#fw-btn-" + action).disabled, true);
    }
  }
});

const factory = "V1.0.3 Sep  6 2026 23:18:16";
const november = "V1.0.3 Nov 11 2026 00:21:02";
function releaseCaps(version) {
  return { patch_version: version, proto_version: 2, flags: version < 5 ? 127 : 255,
    flags2: version < 5 ? 0 : version === 5 ? 0x3f : 0x43f, dual_hid: version === 6 };
}

function firmwareSession(version) {
  const ui = firmwareRenderer();
  const { context, run, state } = ui;
  const starts = [], replies = [], messages = [];
  state.view = "firmware";
  state.status = { service: {}, device: !version ? { state: "absent" } : {
    state: "connected", realtime: true, session_id: "1111222233334444", build: factory, capabilities: releaseCaps(version),
  } };
  state.fwProbe = { platform: "win32", supported: true, dfu_present: false };
  context.window.neos.firmwareStart = async opts => { starts.push({ ...opts }); return { ok: true }; };
  context.window.neos.firmwareStatus = async () => ({ ...state.fwProbe });
  context.window.neos.firmwareReply = async (...args) => { replies.push(args); return { ok: true }; };
  context.toast = msg => messages.push(msg);
  run("api = async () => S.status; renderStatus = () => {}; renderFirmwareView()");
  return { ...ui, starts, replies, messages };
}

test("one-click rescue is the default even when backups exist or the screen driver is wrong", async () => {
  for (const mismatch of [null, "WinUSB"]) {
    const { run, state, get, starts } = firmwareSession(null);
    Object.assign(state.fwProbe, { supports_backup_free_restore: true, screen_driver_mismatch: mismatch });
    run("renderFirmwareView()");
    assert.equal(get("#fw-btn-restore").textContent, "一键救砖");
    await run('startFirmware("restore")');
    assert.deepEqual(starts, [{ mode: "restore", rescue: true, restoreSource: "auto" }]);
  }
});

const baselines = [
  { name: "cloud_20260906_2047", build_string: "V1.0.3 Sep  6 2026 20:47:09", stock_shas: ["a".repeat(64)] },
  { name: "beta_20261111_0021", build_string: november, stock_shas: ["b".repeat(64), "c".repeat(64)] },
];

test("baseline has its own explicit confirmation, including DFU and view reload, independent of backup choice", async () => {
  for (const [index, target] of baselines.entries()) {
    const { run, state, get, starts, replies, context } = firmwareSession(index ? null : 6);
    assert.ok(!get("#fw-backup-select").children.some(o => o.value === "baseline"));
    Object.assign(state.fwProbe, { dfu_present: !!index, supports_baseline_restore: true,
      supports_backup_free_restore: true, baseline_targets: baselines });
    state.fwCustomBackupDir = "local-backup";
    run("renderFirmwareView()");
    assert.ok(get("#fw-backup-select").children.some(o => o.value === "baseline"));
    get("#fw-backup-select").value = "baseline";
    await run('startFirmware("restore")');
    assert.deepEqual(starts, [{ mode: "restore", restoreSource: "baseline", ...(index ? { expectDfu: true } : {}) }]);
    const details = { mode: "restore", restore_source: "baseline", target: target.name, build_string: target.build_string,
      stock_sha256: target.stock_shas.at(-1), snapshot_dir: "pre", backup_dir: null };
    for (const change of [{ restore_source: "backup" }, { build_string: factory }, { stock_sha256: "bad" }, null]) {
      run(`handleFirmwareEvent({type:"prompt",id:"p",kind:"confirm_write",details:${JSON.stringify({ ...details, ...change })}})`);
      if (!change) break;
      assert.match(get("#fw-prompt").text, /不符/);
      await run('replyFirmware("confirm")');
      assert.deepEqual(replies, []);
    }
    state.fwProbe.state = { ...state.fwJob };
    state.fwJob = null;
    await run("refreshFirmwareStatus()");
    assert.match(get("#fw-prompt").text, index ? /11 月内测原版/ : /9 月出厂版会切换到公开版/);
    assert.match(get("#fw-prompt").text, /保留已有备份.*不会自动重装/);
    assert.match(get("#fw-prompt").text, /写入前快照/);
    assert.deepEqual(replies, []);
    const reply = context.window.neos.firmwareReply;
    context.window.neos.firmwareReply = async () => ({ ok: false, error: "目标不符" });
    await run('replyFirmware("confirm")');
    assert.equal(state.fwJob.writing, false);
    context.window.neos.firmwareReply = reply;
    await get("#fw-prompt").querySelectorAll("button").find(b => b.text === "确认恢复官方基准").onclick();
    assert.deepEqual(replies, [["p", "confirm"]]);
    assert.equal(state.fwJob.writing, true);
  }
});

test("a verified baseline stays idle until a normal install, then display verification remains opt-in", async () => {
  for (const [index, target] of baselines.entries()) {
    const { run, state, get, starts } = firmwareSession(null);
    Object.assign(state.fwProbe, { supports_baseline_restore: true, baseline_targets: baselines });
    state.status.runner = { state: "stopped" };
    state.status.device = { state: "idle" };
    const result = { type: "done", mode: index ? "restore" : "already_stock", restore_source: "baseline",
      target: target.name, build_string: target.build_string, stock_sha256: target.stock_shas.at(-1),
      info: { model: "ZG06_2.31_V2.0", build: target.build_string, realtime: false }, baseline_verified: true };
    state.fwJob = { mode: "restore", active: false, restoreSource: "baseline", result, logs: [] };
    run("renderFirmwareView()");
    assert.match(get("#fw-hero-title").text, index ? /11 月内测原版已通过启动验证/ : /9 月官方公开版已通过启动验证/);
    assert.equal(get("#fw-btn-verify").disabled, true);
    assert.equal(get("#fw-btn-patch").text, "重新打补丁");
    assert.deepEqual(starts, []);
    state.status.device = { state: "connected", realtime: false, build: factory };
    run("renderFirmwareView()");
    assert.doesNotMatch(get("#fw-hero-title").text, /已通过启动验证/);
    state.status.device = { state: "idle" };
    run("renderFirmwareView()");
    await run('startFirmware("patch")');
    assert.deepEqual(starts, [{ mode: "patch" }]);
    state.fwJob = { active: false, mode: "patch", logs: [], result: { type: "done", mode: "patch",
      display_verified: false, info: { ...releaseCaps(6), realtime: true } } };
    run("renderFirmwareView()");
    assert.equal(get("#fw-hero-title").text, "固件已启动");
    assert.equal(get("#fw-btn-verify").disabled, false);
    assert.equal(starts.length, 1);
    await run('startFirmware("verify")');
    assert.deepEqual(starts.at(-1), { mode: "verify" });
  }
});

test("September public V5 still offers the normal V6 upgrade and manual selection", async () => {
  const { run, state, get, starts } = firmwareSession(5);
  state.status.device.build = baselines[0].build_string;
  state.view = "screen";
  run("renderFirmwareUpgradeChrome()");
  assert.equal(get("#fw-global-banner").classes.has("hidden"), false);
  state.view = "firmware";
  run("renderFirmwareView()");
  assert.equal(get("#fw-btn-patch").text, "立即升级");
  assert.equal(get("#fw-btn-verify").disabled, false);
  assert.equal(get("#fw-btn-patch").disabled, false);
  assert.equal(get("#fw-btn-version").disabled, false);
  await run('startFirmware("patch")');
  assert.deepEqual(starts, [{ mode: "patch" }]);
});

test("firmware previews simultaneous official and patch changes without changing the selected operation", async () => {
  const { state, run, get, starts, replies } = firmwareSession(5);
  state.fwProbe.upgrade_target = { build_string: november, label: "内测版" };
  run("renderFirmwareView()");
  assert.match(get("#fw-official").text, /出厂版.*→.*内测版/);
  assert.match(get("#fw-patch").text, /V5.*→.*V6/);
  assert.deepEqual(starts, []);
  await run('startFirmware("patch")');
  assert.deepEqual(starts, [{ mode: "patch" }]);
  state.fwJob.prompt = { id: "p", kind: "confirm_write", details: { mode: "patch", ...releaseCaps(6),
    source_kind: "official_base_upgrade", device_build_string: factory, build_string: november } };
  run("renderFirmwareView()");
  const sheet = get("#fw-prompt").querySelectorAll("details")[0];
  sheet.open = true;
  run("renderFirmwareView()");
  assert.equal(get("#fw-prompt").querySelectorAll("details")[0], sheet);
  assert.match(get("#fw-prompt").text, /出厂版.*→.*内测版/);
  state.fwJob.targetChanged = true;
  run("renderFirmwareView()");
  assert.match(get("#fw-prompt").text, /不符/);
  assert.deepEqual(replies, []);
});

test("spacing in the same official build never offers a base update", () => {
  const { state, run, get } = firmwareSession(6);
  state.fwProbe.upgrade_target = { build_string: factory.replace("  ", " ") };
  run("renderFirmwareView()");
  assert.equal(get("#fw-btn-patch").disabled, true);
  assert.doesNotMatch(get("#fw-official").text, /→/);
});

test("the firmware tracker labels per-phase percentages and does not invent them between steps", () => {
  const { state, run, get } = firmwareSession(5);
  state.fwJob = { active: true, step: 4, mode: "patch", total: 6, logs: [] };
  run("renderFirmwareView()");
  assert.equal(get("#fw-steps").children[3]["aria-current"], "step");
  assert.equal(get("#fw-progress-pct").text, "");
  run('handleFirmwareEvent({ type:"progress", phase:"download", percent:60, detail:"正在下载" })');
  assert.equal(get("#fw-progress-pct").text, "下载 60%");
  run('handleFirmwareEvent({ type:"step", step:5 })');
  assert.ok(get("#fw-progress-bar").classes.has("hidden"));
  assert.equal(get("#fw-steps").children[4]["aria-current"], "step");
});

test("firmware history filters issues and the failure card copies the matching sanitized operation", async () => {
  const { context, state, run, get } = firmwareSession(6);
  const copies = [];
  context.window.neos.copyText = async text => { copies.push(text); return { ok: true }; };
  state.fwProbe = { ...state.fwProbe, activity: [
    { at_ms: 10, mode: "verify", outcome: "verified", confirmed: 300 },
    { at_ms: 8, id: 7, mode: "patch", version: 6, outcome: "error", phase: "display",
      build: factory, code: "DISPLAY_UNVERIFIED", checkpoint: "startup_checked", winerror: 31 },
  ] };
  state.fwJob = { mode: "patch", active: false, logs: ["private-path"], result: {
    type: "error", historyId: 7, code: "DISPLAY_UNVERIFIED", message: "private-reason",
  } };
  run("renderFirmwareView()");
  assert.equal(get("#fw-history").children.length, 2);
  get("#fw-errors-only").checked = true;
  run("renderFirmwareActivity(S.fwProbe)");
  assert.equal(get("#fw-history").children.length, 1);
  const copy = id => get(id).querySelectorAll("button").find(b => b.text === "复制摘要").onclick();
  await copy("#fw-history");
  await copy("#fw-result");
  assert.equal(copies[0], copies[1]);
  assert.match(copies[0], /DISPLAY_UNVERIFIED.*WinError 31.*启动检查通过/);
  assert.ok(copies[0].includes(factory));
  assert.doesNotMatch(copies[0], /private-|300 帧/);
});

test("failed transfers expose local incident history without probing USB or applying stale reads", async () => {
  const { context, state, run, get } = firmwareSession(6);
  state.status.device.dual_hid = { active: false, error: "private-device" };
  context.window.neos.firmwareStatus = () => assert.fail("unexpected USB probe");
  context.window.neos.firmwareActivity = async () => [{ at_ms: 1, mode: "screen", outcome: "error",
    stage: "EP0 Feature", winerror: 31, lost: true, disconnectError: 1167 }];
  run("renderFirmwareView()");
  assert.match(get("#fw-state-desc").text, /常规 HID/);
  assert.equal(get("#fw-btn-issues").classes.has("hidden"), false);
  await run("refreshFirmwareActivity()");
  assert.match(get("#fw-history").text, /连接断开.*EP0 Feature.*WinError 31.*WinError 1167/);
  const pending = run("refreshFirmwareActivity()");
  state.fwProbe = { supported: true };
  await pending;
  assert.equal(state.fwProbe.activity, undefined);
});

test("V6 verification shows the active transport even when firmware advertises both", () => {
  const { run, state, get } = firmwareSession(6);
  state.status.device.build = baselines[0].build_string;
  state.status.device.dual_hid = { active: true, serialized: true, frames: 3, error: null };
  run("renderFirmwareView()");
  assert.match(get("#fw-verify-hint").text, /双通道 HID 兼容模式.*不刷写固件/);
  assert.match(get("#fw-env-facts").text, /双通道 HID 兼容模式/);
  state.status.device.dual_hid = { active: false, frames: 0, error: null };
  run("renderFirmwareView()");
  assert.match(get("#fw-verify-hint").text, /常规 HID.*不刷写固件/);
  assert.match(get("#fw-env-facts").text, /常规 HID/);
  assert.equal(get("#fw-btn-verify").disabled, false);
  assert.equal(get("#fw-btn-patch").classes.has("hidden"), true);
});

function runningDisplay(version = 6) {
  const ui = firmwareSession(version);
  ui.state.status.pages = ui.state.pages;
  ui.state.status.runner = { state: "running", visible: true };
  Object.assign(ui.state.status.device, {
    dual_hid: { active: version === 6 }, display_trace: { confirmed: 5 }, verification: null,
  });
  ui.run("renderFirmwareView()");
  return ui;
}

test("normal verification checks the active display without starting a firmware job or hiding upgrades", async () => {
  for (const version of [5, 6]) {
    const { run, state, starts, context, get } = runningDisplay(version);
    const dev = state.status.device;
    const calls = [];
    context.api = async (method, path, body) => {
      if (method === "POST") calls.push([path, { ...body }]);
      return state.status;
    };
    assert.equal(get("#fw-btn-verify").text, "快速验证");
    await run('startFirmware("verify")');
    assert.deepEqual(calls, [["/api/screen/verify", { session_id: dev.session_id }]]);
    assert.deepEqual(starts, []);
    assert.equal(state.fwJob, null);
    dev.verification = { session_id: dev.session_id, version, state: "observing" };
    run("renderFirmwareView()");
    assert.equal(get("#fw-btn-verify").disabled, true);
    assert.match(get("#fw-state-desc").text + get("#fw-verify-hint").text, /后台观察 10 秒/);
    if (version === 5) assert.equal(get("#fw-btn-patch").disabled, false);
    dev.verification.state = "verified";
    run("renderFirmwareView()");
    assert.match(get("#fw-state-desc").text + get("#fw-verify-hint").text, /未发现传输异常|稳定性验证已通过/);
    dev.session_id = "another";
    run("renderFirmwareView()");
    assert.doesNotMatch(get("#fw-state-desc").text + get("#fw-verify-hint").text, /未发现传输异常|稳定性验证已通过/);
    await run('startFirmware("verify", { full: true })');
    assert.deepEqual(starts, [{ mode: "verify" }]);
  }
});

test("a hidden page prompts a knob turn, errors and unconfirmed writes keep full verification", async () => {
  const { run, state, starts, get } = runningDisplay();
  state.status.runner.visible = false;
  run("renderFirmwareView()");
  assert.match(get("#fw-verify-hint").text, /旋钮/);
  await run('startFirmware("verify")');
  assert.deepEqual(starts, []);
  state.status.runner.visible = true;
  const dev = state.status.device;
  dev.verification = { session_id: dev.session_id, version: 6, state: "failed", code: "FRAME_TIMEOUT" };
  run("renderFirmwareView()");
  assert.match(get("#fw-hero-title").text, /未通过/);
  assert.equal(get("#fw-btn-verify").text, "完整验证");
  dev.verification = null;
  dev.display_trace.first_error = { stage: "EP0" };
  run("renderFirmwareView()");
  assert.equal(get("#fw-btn-verify").text, "完整验证");
  dev.display_trace.first_error = null;
  state.fwJob = { mode: "patch", step: 6, logs: [], result: { type: "done", mode: "patch", display_verified: false } };
  run("renderFirmwareView()");
  await run('startFirmware("verify")');
  assert.deepEqual(starts, [{ mode: "verify" }]);
});

test("verification starts only on request, does not flash and stays cancellable through all four stages", async () => {
  for (const scenario of ["dfu", "absent", "unstable", 3, 4, 5, 6]) {
    const { run, state, starts, get } = firmwareSession(typeof scenario === "number" ? scenario : null);
    if (scenario === 6) state.status.device.dual_hid = { active: true, frames: 0, error: null };
    if (scenario === "dfu") state.fwProbe.dfu_present = true;
    if (scenario === "unstable") state.status.runner = { state: "error", error_code: "SCREEN_UNSTABLE" };
    run("renderFirmwareView()");
    assert.deepEqual(starts, []);
    assert.match(get("#fw-verify-hint").text, /不刷写固件/);
    if (scenario === 6) assert.match(get("#fw-verify-hint").text, /保留双通道 HID/);
    await run('startFirmware("verify"); startFirmware("verify")');
    assert.deepEqual(starts, [{ mode: "verify" }]);
    assert.equal(state.fwJob.total, 4);
    for (const [phase, step] of [["reconnect", 2], ["boot", 2], ["trial", 3], ["display", 4]]) {
      run(`handleFirmwareEvent({type:"step",step:${step}});handleFirmwareEvent({type:"progress",phase:"${phase}"})`);
      assert.equal(get("#fw-job-step").text, `第 ${step} / 4 步`);
      assert.equal(get("#fw-btn-cancel").disabled, false);
      assert.doesNotMatch(get("#fw-state-desc").text, /已写入/);
    }
    assert.match(get("#fw-state-desc").text, /已启动/);
  }
});

function selectRelease(ui, version) {
  ui.get("#fw-version").value = String(version);
  ui.run("renderFirmwareView()");
  assert.equal(ui.get("#fw-btn-version").text, `强制刷入 V${version}`);
}

test("one manual selector confirms the chosen release, including after a reload, without changing the default", async () => {
  for (const targetVersion of [3, 4, 5, 6]) {
    const ui = firmwareSession(6);
    const { run, state, get, starts, replies } = ui;
    assert.deepEqual(get("#fw-version").children.map(opt => opt.value), ["6", "5", "4", "3"]);
    selectRelease(ui, targetVersion);
    assert.deepEqual(starts, []);
    await run(`startFirmware("patch", {targetVersion:${targetVersion}})`);
    assert.deepEqual(starts, [{ mode: "patch", targetVersion, force: true }]);
    run(`handleFirmwareEvent({type:"started", mode:"patch", targetVersion:${targetVersion}, force:true})`);
    assert.equal(get("#fw-version").disabled, true);
    assert.match(get("#fw-hero-title").text, new RegExp(`V${targetVersion}`));
    const prompt = changes => {
      const details = { mode: "patch", build_string: factory, ...releaseCaps(targetVersion), ...changes };
      run(`handleFirmwareEvent({type:"prompt", id:"a", kind:"confirm_write", details:${JSON.stringify(details)}})`);
    };
    for (const changes of [{ patch_version: undefined }, { patch_version: targetVersion === 3 ? 4 : 3 },
      { flags: 0 }, { flags2: 0x43e }, { build_string: november }]) {
      prompt(changes);
      assert.match(get("#fw-prompt").text, /不符/);
      assert.equal(get("#fw-prompt").querySelectorAll("button").length, 1);
      await run('replyFirmware("confirm")');
      assert.deepEqual(replies, []);
    }
    prompt({});
    assert.match(get("#fw-prompt").text, /保留当前原厂版本/);
    if (targetVersion < 5) assert.match(get("#fw-prompt").text, /实时调光和双通道 HID/);
    state.fwProbe.state = { ...state.fwJob };
    state.fwJob = null;
    get("#fw-version").value = "6";
    await run("refreshFirmwareStatus()");
    assert.equal(get("#fw-version").value, String(targetVersion));
    assert.deepEqual(replies, []);
    const confirm = get("#fw-prompt").querySelectorAll("button").find(b => b.text === `确认强制刷入 V${targetVersion}`);
    await confirm.onclick();
    assert.deepEqual(replies, [["a", "confirm"]]);
    assert.equal(state.fwJob.writing, true);
    run('handleFirmwareEvent({type:"progress",phase:"flash",percent:90})');
    assert.doesNotMatch(get("#fw-state-desc").text, /固件已写入/);
    run('handleFirmwareEvent({type:"progress",phase:"flash",percent:100});handleFirmwareEvent({type:"step",step:6})');
    assert.match(get("#fw-state-desc").text, /固件已写入/);
  }
  const normal = firmwareSession(5);
  selectRelease(normal, 3);
  await normal.run('startFirmware("patch")');
  assert.deepEqual(normal.starts, [{ mode: "patch" }]);
});

test("a late started event cannot replace the requested release, even when V3 and V4 flags match", async () => {
  const ui = firmwareSession(6);
  selectRelease(ui, 3);
  await ui.run('startFirmware("patch", {targetVersion:3})');
  ui.run('handleFirmwareEvent({type:"started", mode:"patch", targetVersion:4, force:true})');
  const details = { ...releaseCaps(4), mode: "patch", build_string: factory };
  ui.run(`handleFirmwareEvent({type:"prompt", id:"a", kind:"confirm_write",details:${JSON.stringify(details)}})`);
  assert.match(ui.get("#fw-prompt").text, /不符/);
  await ui.run('replyFirmware("confirm")');
  assert.deepEqual(ui.replies, []);
});

test("release catalog checks the normalized stock build and never silently substitutes a release", async () => {
  const ui = firmwareSession(6);
  const { get, state, starts, run } = ui;
  const option = version => get("#fw-version").children.find(item => Number(item.value) === version);
  state.status.device.build = november;
  run("renderFirmwareView()");
  assert.equal(option(3).disabled, true);
  assert.match(get("#fw-version-desc").text, /不支持 V3/);
  state.fwProbe.release_catalog = [3, 4, 5, 6].map(version => ({
    ...releaseCaps(version), version, builds: version === 3 ? [factory] : [factory, november],
  }));
  selectRelease(ui, 3);
  assert.equal(get("#fw-btn-version").disabled, true);
  await run('startFirmware("patch",{targetVersion:3})');
  assert.deepEqual(starts, []);
  assert.equal(get("#fw-version").value, "3");
  state.status.device.build = factory.replace("  ", " ");
  run("renderFirmwareView()");
  assert.equal(option(3).disabled, false);
  assert.equal(get("#fw-btn-version").disabled, false);
  await run('startFirmware("patch",{targetVersion:4}); startFirmware("patch",{targetVersion:2})');
  assert.deepEqual(starts, []);
  state.fwProbe.release_catalog = state.fwProbe.release_catalog.filter(item => item.version !== 3);
  run("renderFirmwareView()");
  assert.equal(option(3).disabled, true);
  assert.equal(get("#fw-btn-version").disabled, true);
});

test("manual selection remains available after a failed verification and rejects conflicts, errors and fake devices", async () => {
  for (const [state, runner] of [["idle", "stopped"], ["absent", "error"], ["connected", "error"]]) {
    const ui = firmwareSession(5);
    ui.state.status.device.state = state;
    ui.state.status.runner = { state: runner, error_code: runner === "error" ? "SCREEN_UNSTABLE" : null };
    ui.state.fwJob = { active: false, logs: [], result: { type: "error", code: "DISPLAY_UNVERIFIED" } };
    selectRelease(ui, 5);
    await ui.run('startFirmware("patch", {targetVersion:5})');
    assert.deepEqual(ui.starts, [{ mode: "patch", targetVersion: 5, force: true }]);
  }
  for (const probe of [{ fake: true }, { error: "读取失败" }, { dfu_error: "读取失败" }]) {
    const ui = firmwareSession(6);
    Object.assign(ui.state.fwProbe, probe);
    selectRelease(ui, 5);
    await ui.run('startFirmware("patch", {targetVersion:5})');
    assert.deepEqual(ui.starts, []);
  }
});

test("manual firmware requests stop when the fresh device, session or selection no longer matches", async () => {
  for (const change of [{ state: "absent" }, { session_id: "new" }, { build: november }, null]) {
    const ui = firmwareSession(5);
    selectRelease(ui, 4);
    ui.context.api = async () => {
      if (!change) ui.get("#fw-version").value = "5";
      return { device: { ...ui.state.status.device, ...change } };
    };
    await ui.run('startFirmware("patch", {targetVersion:4})');
    assert.deepEqual(ui.starts, []);
  }
});

test("firmware write and boot alone never imply verified display, on any supported release", () => {
  for (const version of [3, 4, 5, 6]) {
    const { run, state, get } = firmwareSession(version);
    for (const mode of ["patch", "already_latest", "verify"]) {
      const result = { type: "done", mode, info: { patch_version: version }, display: { session_id: state.status.device.session_id } };
      state.fwJob = { active: false, mode, result, logs: [] };
      for (const flag of [undefined, false, true]) {
        result.display_verified = flag;
        run("renderFirmwareView()");
        assert.equal(get("#fw-hero-title").text.includes("已确认显示"), flag === true);
        if (!flag) assert.match(get("#fw-result").text, /画面尚未确认.*完整验证/);
        else assert.match(get("#fw-ver-pill").text, new RegExp(`第 ${version} 版`));
      }
    }
    state.status.device = { state: "absent", last_display_trace: { seq: 3, stage: "send", channel: "dual",
      bytes: 123, confirmed: 2, dual_confirmed: 1, first_ms: 24.1,
      first_error: { seq: 3, stage: "EP0 Feature", kind: "OSError", winerror: 31 } } };
    run("renderFirmwareView()");
    assert.doesNotMatch(get("#fw-hero-title").text, /已确认显示/);
    assert.match(get("#fw-env-facts").text, /上次显示.*首帧 24 ms.*123 字节.*EP0 Feature.*WinError 31.*序号 3/);
    state.fwJob.result = { type: "error", code: "DISPLAY_UNVERIFIED", message: "启动后连接断开" };
    run("renderFirmwareView()");
    assert.match(get("#fw-result").text, /画面尚未确认.*启动后连接断开.*导出诊断记录/);
  }
});

test("diagnostic export remains available offline, serializes requests and respects cancellation", async () => {
  const { context, run, get, messages } = firmwareSession(null);
  const requests = [];
  context.window.neos.exportFirmwareTrace = () => new Promise(resolve => requests.push(resolve));
  for (const result of [{ canceled: true }, { ok: true }, { ok: false, error: "写入失败" }]) {
    const pending = run("exportFirmwareTrace()");
    await run("exportFirmwareTrace()");
    assert.equal(requests.length, 1);
    assert.equal(get("#fw-btn-export").disabled, true);
    requests.shift()(result);
    await pending;
    assert.equal(get("#fw-btn-export").disabled, false);
  }
  assert.deepEqual(messages, ["已导出诊断记录", "写入失败"]);
});

test("a later connection, even with the same model and version, cannot inherit display verification", () => {
  const { state, run, get } = firmwareSession(6);
  const session_id = "0102030405060708";
  state.status.device.session_id = session_id;
  state.fwJob = { active: false, logs: [], result: { type: "done", mode: "verify", display_verified: true,
    display: { session_id, dual_confirmed: 10 }, info: { patch_version: 6 } } };
  run("renderFirmwareView()");
  assert.match(get("#fw-hero-title").text, /已确认显示/);
  state.status.device.session_id = "1234567890abcdef";
  run("renderFirmwareView()");
  assert.doesNotMatch(get("#fw-hero-title").text, /已确认显示/);
  assert.match(get("#fw-state-desc").text, /尚未确认画面/);
});

test("firmware view and banner agree on V5 experiments, V6 extensions and newer releases", () => {
  const { run, state, get } = firmwareRenderer();
  state.fwProbe = { platform: "win32", supported: true, latest_patch_version: 6,
    latest_flags: 255, latest_flags2: 0x43f };
  state.view = "screen";
  function render(version, flags2, update) {
    state.status = { service: {}, device: {
      state: "connected", realtime: true,
      capabilities: { patch_version: version, flags: 255, flags2, dual_hid: Boolean(flags2 & 0x400) },
      dual_hid: { active: false, frames: 0, error: "single HID fallback" },
    } };
    run("renderFirmwareView(); renderFirmwareUpgradeChrome()");
    assert.equal(get("#fw-global-banner").classes.has("hidden"), !update);
    assert.equal(get("#fw-btn-patch").classes.has("hidden"), !update);
    assert.equal(get("#fw-btn-patch").disabled, !update);
    if (update) assert.equal(get("#fw-hero-title").text, get("#fw-banner-title").text);
  }
  render(5, 0x43f, true);
  assert.match(get("#fw-banner-title").text, /第 6 版/);
  assert.match(get("#fw-whatsnew-list").text, /双通道 HID/);
  render(6, 0x3f, true);
  assert.equal(get("#fw-btn-patch").text, "立即更新");
  assert.match(get("#fw-banner-desc").text, /双通道 HID/);
  render(6, 0x43f, false);
  assert.equal(get("#fw-hero-title").text, "已是最新版本");
  assert.equal(get("#fw-btn-version").text, "强制刷入 V6");
  render(7, 0xc3f, false);
  assert.match(get("#fw-hero-title").text, /较新版本/);
  assert.equal(get("#fw-btn-patch").disabled, true);
});

test("drawer presets follow both switches and edit the service's normalized options", () => {
  const { context, run } = renderer("darwin");
  const nodes = new Map();
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element("div"));
    return nodes.get(selector);
  };
  context.document.querySelector = get;
  context.URLSearchParams = URLSearchParams;
  context.renderServerDrawerPreview = () => {};
  const state = run("S");
  const pairs = [["1", "1"], ["1", "0"], ["0", "1"], ["0", "0"]];
  state.widgets = [{
    name: "custom",
    options: ["a", "b"].map(key => ({ key, type: "bool", on: "1", off: "0", default: true })),
    variants: pairs.map(([a, b]) => ({ label: a + b, options: { a, b } })),
  }];
  const options = { b: "0", extra: "keep" };
  state.pages = [{ name: "custom", entry: "custom?legacy=old", options }];
  run('openDrawer({ mode: "edit", index: 0 })');
  const presets = () => get("#d-variants").querySelectorAll("button");
  const switches = () => get("#d-options").querySelectorAll("input");
  function check(label, expected) {
    const [name, params] = get("#d-entry").textContent.split("?");
    assert.equal(name, "custom");
    assert.deepEqual(Object.fromEntries(new URLSearchParams(params)), { ...expected, extra: "keep" });
    assert.equal(switches().map(s => Number(s.checked)).join(""), label);
    assert.deepEqual(presets().filter(b => b.classList.contains("active")).map(b => b.text), [label]);
    for (const button of presets()) assert.equal(button["aria-pressed"], String(button.text === label));
  }
  function toggle(index) {
    const input = switches()[index];
    input.checked = !input.checked;
    input.onchange();
  }
  check("10", { b: "0" });
  toggle(0);
  check("00", { a: "0", b: "0" });
  toggle(1);
  check("01", { a: "0" });
  toggle(0);
  check("11", {});
  presets()[1].onclick();
  check("10", { b: "0" });
  assert.deepEqual(options, { b: "0", extra: "keep" });
});

test("the editor declaration routes file pickers, local crop previews and Page 5 across page names", async () => {
  const { context, run } = renderer("win32");
  const nodes = new Map(), picked = [], previews = [];
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element("div"));
    return nodes.get(selector);
  };
  context.document.querySelector = get;
  context.clearTimeout = clearTimeout;
  context.window.neos.pickImage = async () => { picked.push("image"); return "/a.png"; };
  context.window.neos.pickMedia = async () => { picked.push("media"); return "/b.mp4"; };
  context.window.neos.pickFile = async extensions => { picked.push(extensions.join()); return "/c.txt"; };
  context.renderServerDrawerPreview = () => previews.push("html");
  context.ensureDrawerCrop = () => ({ sync: options => { previews.push(options.src); return true; } });
  const state = run("S");
  const source = { key: "src", type: "file", accept: ["txt"] };
  async function open(name, editor) {
    const page = { name, options: [source] };
    if (editor !== undefined) page.media_editor = editor;
    state.widgets = [page];
    await run("pickFileAndOpenDrawer(S.widgets[0])");
    assert.equal(get("#d-save-page5").classes.has("hidden"), !run("isMediaWidget(S.widgets[0])"));
  }
  for (const [name, editor, kind, file] of [
    ["artwork", "image", "image", "/a.png"], ["clip", "media", "media", "/b.mp4"],
    ["neos_photo", undefined, "image", "/a.png"], ["neos_media", undefined, "media", "/b.mp4"],
  ]) {
    await open(name, editor);
    assert.equal(picked.pop(), kind);
    assert.equal(previews.pop(), file);
    assert.ok(!get("#d-save-page5").classes.has("hidden"));
    state.drawer.options.src = "";
    await run("drawerPrimary()");
    assert.equal(picked.pop(), kind);
    assert.equal(previews.pop(), file);
    await get("#d-options").querySelectorAll("button")[0].onclick();
    assert.equal(picked.pop(), kind);
    assert.equal(previews.pop(), file);
    state.drawer.options.src = "https://example.com/photo.png";
    run("updateDrawerPreview()");
    assert.equal(previews.pop(), "html");
  }
  for (const [name, editor] of [["overlay", undefined], ["neos_media", ""], ["neos_photo", "unknown"]]) {
    await open(name, editor);
    assert.equal(picked.length, 0);
    assert.ok(get("#d-save-page5").classes.has("hidden"));
    assert.equal(previews.pop(), "html");
    await get("#d-options").querySelectorAll("button")[0].onclick();
    assert.equal(picked.pop(), "txt");
    assert.equal(previews.pop(), "html");
    assert.ok(get("#d-crop-stage").classes.has("hidden"));
  }
});

test("cycle labels follow the editor declaration regardless of catalog and status arrival order", async () => {
  for (const catalogFirst of [false, true]) {
    const { context, run } = renderer("darwin");
    const cycle = new Element("div");
    context.URLSearchParams = URLSearchParams;
    context.document.querySelector = s => s === "#cycle" ? cycle : new Element("div");
    context.document.querySelectorAll = () => [];
    context.document.createElement = tag => Object.assign(new Element(tag), { addEventListener() {} });
    context.document.createTextNode = text => text;
    context.api = async () => [{ name: "custom", media_editor: "image" }, { name: "neos_media", media_editor: "" }];
    context.renderLibrary = context.renderScreenActions = context.renderScreenOptions = context.renderMacScreenHint = () => {};
    if (catalogFirst) await run("loadWidgets()");
    run("S").pages = ["custom", "neos_media"].map(name => ({
      name, known: true, title: name, entry: name, options: { src: "/local/album.png" },
    }));
    run("renderCycle()");
    if (!catalogFirst) await run("loadWidgets()");
    const labels = cycle.querySelectorAll(".name");
    assert.equal(labels[0].querySelectorAll(".filename")[0].title, "/local/album.png");
    assert.equal(labels[1].text, "neos_media");
  }
});

test("empty option values match defaults in combo presets, including an empty bool on-value", () => {
  const { context } = renderer("win32");
  const widget = {
    options: [{ key: "mode", type: "select", default: "light" }, { key: "flag", type: "bool", on: "", off: "0" }],
    variants: [{ options: { mode: "light", flag: "" } }, { options: { mode: "dark", flag: "0" } }],
  };
  assert.equal(context.activeVariantIndex({ mode: "" }, widget), 0);
  assert.equal(context.activeVariantIndex({ mode: "dark", flag: "0" }, widget), 1);
  assert.equal(context.activeVariantIndex({ mode: "dark" }, widget), -1);
});

test("screen preview renders active page declared options inline and coalesces live updates", async () => {
  const html = read("app/renderer/index.html");
  assert.doesNotMatch(html, /id="screen-variants"/);
  assert.match(html, /<form\b[^>]*id="screen-options"/);

  const { context, run } = renderer("win32");
  const nodes = new Map();
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element("div"));
    return nodes.get(selector);
  };
  context.document.querySelector = get;
  context.URLSearchParams = URLSearchParams;
  context.setTimeout = setTimeout;
  context.clearTimeout = clearTimeout;

  const calls = [];
  const pending = [];
  context.api = (method, route, body) => new Promise(resolve => {
    calls.push([method, route, JSON.parse(JSON.stringify(body))]);
    pending.push(resolve);
  });
  context.setPagesFrom = async promise => {
    const pages = await promise;
    if (!pages) return false;
    run("S").pages = pages;
    run("renderScreenOptions()");
    return true;
  };

  const state = run("S");
  state.widgets = [
    {
      name: "neos_vu",
      options: [
        { key: "style", type: "select", label: "背光", default: "warm", choices: [["warm", "暖象牙"], ["blue", "冰蓝"], ["vfd", "青瓷"]] },
        { key: "spec", type: "bool", label: "显示频谱", on: "", off: "0", default: true },
        { key: "damping", type: "select", label: "指针阻尼", default: "medium", choices: [["fast", "灵敏"], ["medium", "标准"], ["slow", "平缓"]] },
      ],
    },
    {
      name: "neos_pomodoro",
      options: [
        { key: "work", type: "number", label: "专注分钟数", default: "25" },
        { key: "break", type: "number", label: "短休分钟数", default: "5" },
        { key: "note", type: "text", label: "附言", default: "" },
      ],
    },
    { name: "neos_clock", options: [] },
  ];
  state.pages = [
    { name: "neos_vu", entry: "neos_vu", options: {} },
    { name: "neos_pomodoro", entry: "neos_pomodoro", options: {} },
    { name: "neos_clock", entry: "neos_clock", options: {} },
  ];
  state.status = { runner: { state: "running", visible: true, page_index: 0 } };

  run("renderScreenOptions()");
  const host = get("#screen-options");
  assert.ok(!host.classList.contains("hidden"));
  const buttons = () => host.querySelectorAll("button");
  const inputs = () => host.querySelectorAll("input");
  assert.deepEqual(buttons().map(b => b.text), ["暖象牙", "冰蓝", "青瓷", "灵敏", "标准", "平缓"]);
  assert.equal(inputs().length, 1);
  assert.equal(inputs()[0].id, "screen-opt-spec");
  assert.equal(inputs()[0].role, "switch");
  assert.equal(inputs()[0].checked, true);

  // Rapid back-to-back changes coalesce into a second serialized request with both options.
  buttons()[1].onclick(); // style=blue
  inputs()[0].checked = false;
  inputs()[0].onchange(); // spec=0 while first request is still in flight
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0], ["POST", "/api/pages/replace", { index: 0, entry: "neos_vu?style=blue" }]);

  pending.shift()([{ name: "neos_vu", entry: "neos_vu?style=blue", options: { style: "blue" } }, state.pages[1], state.pages[2]]);
  await new Promise(r => setImmediate(r));
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1], ["POST", "/api/pages/replace", { index: 0, entry: "neos_vu?style=blue&spec=0" }]);
  pending.shift()([{ name: "neos_vu", entry: "neos_vu?style=blue&spec=0", options: { style: "blue", spec: "0" } }, state.pages[1], state.pages[2]]);
  await new Promise(r => setImmediate(r));

  // External update (e.g. from drawer or knob action) syncs existing controls in-place without rebuilding DOM.
  const firstBtnRef = buttons()[0];
  state.pages[0] = { name: "neos_vu", entry: "neos_vu?style=vfd&damping=fast", options: { style: "vfd", damping: "fast" } };
  run("renderScreenOptions()");
  assert.equal(buttons()[0], firstBtnRef);
  assert.deepEqual(buttons().filter(b => b.classList.contains("active")).map(b => b.text), ["青瓷", "灵敏"]);
  assert.equal(inputs()[0].checked, true);

  // Paired number inputs sit in 2-column grid, keep focused text undisturbed across status ticks, and respect IME composition.
  state.status.runner.page_index = 1;
  run("renderScreenOptions()");
  const rows = host.children;
  assert.ok(rows[0].classList.contains("opt-num-pair"));
  assert.ok(rows[1].classList.contains("opt-num-pair"));
  const noteInput = inputs()[2];
  context.document.activeElement = noteInput;
  noteInput.value = "开会";
  noteInput.oninput();
  let prevented = false;
  noteInput.onkeydown({ key: "Enter", isComposing: true, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  assert.equal(calls.length, 2); // still waiting on debounce, IME Enter ignored
  run("renderScreenOptions()");
  assert.equal(noteInput.value, "开会"); // periodic tick did not clobber focused input
  noteInput.onkeydown({ key: "Enter", isComposing: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(calls.length, 3);
  assert.deepEqual(calls[2], ["POST", "/api/pages/replace", { index: 1, entry: "neos_pomodoro?note=%E5%BC%80%E4%BC%9A" }]);
  pending.shift()([state.pages[0], { name: "neos_pomodoro", entry: "neos_pomodoro?note=%E5%BC%80%E4%BC%9A", options: { note: "开会" } }, state.pages[2]]);
  await new Promise(r => setImmediate(r));
  context.document.activeElement = null;

  // Pages with no options or hidden/stock pages hide the panel cleanly.
  state.status.runner.page_index = 2;
  run("renderScreenOptions()");
  assert.ok(host.classList.contains("hidden"));
  assert.equal(host.children.length, 0);

  state.status.runner.page_index = 0;
  state.status.runner.visible = false;
  run("renderScreenOptions()");
  assert.ok(host.classList.contains("hidden"));
});

test("shortcut recorder distinguishes Command from Windows, including modified Escape", () => {
  for (const [platform, mod] of [["darwin", "cmd"], ["win32", "win"]]) {
    const { run } = renderer(platform);
    assert.equal(run('shortcutFrom({code:"KeyA", metaKey:true})'), mod + "+a");
    assert.equal(run('shortcutFrom({code:"Escape", metaKey:true})'), mod + "+esc");
    assert.equal(run('shortcutFrom({code:"MetaLeft", metaKey:true})'), null);
  }
});

test("key and dial assignments require explicit confirmation, while editing a macro only changes its draft", () => {
  const { run, context, kb } = renderer("darwin");
  const chosen = [];
  context.pick = code => chosen.push(code);
  kb.state = {};
  const disable = { code: 0, label: "", name: "无" };
  const a = { code: 4, label: "A", name: "A" };
  const mute = { code: 0xa8, label: "Mute", name: "静音" };
  kb.catalog = { keycodes: [{ group: "常用", keys: [disable] }, { group: "媒体与系统", keys: [mute, a] }] };
  kb.codeMap = new Map([disable, a, mute].map(k => [k.code, k]));
  const picker = run('keyPicker({ current: 4, title: "基础层", confirm: true, onPick: pick })');
  const save = picker.querySelectorAll(".primary")[0];
  assert.equal(save.disabled, true);
  picker.querySelectorAll(".kb-code").find(b => b.dataset.code == mute.code).onclick();
  assert.equal(save.disabled, false);
  assert.deepEqual(chosen, []);
  assert.equal(picker.querySelectorAll(".kb-next")[0].text, "静音");
  save.onclick();
  assert.deepEqual(chosen, [0xa8]);
  const record = picker.querySelectorAll(".kb-record")[0];
  const event = { code: "KeyA", key: "a", ctrlKey: true, stopPropagation() {}, preventDefault() {} };
  record.onkeydown(event);
  assert.equal(picker.querySelectorAll(".kb-next")[0].text, "静音");
  record.onclick();
  record.onkeydown(event);
  assert.deepEqual(chosen, [0xa8]);
  assert.equal(picker.querySelectorAll(".kb-next")[0].text, "Ctrl + A");
  save.onclick();
  assert.deepEqual(chosen, [0xa8, 0x104]);
  record.onclick();
  record.onkeydown({ ...event, code: "Escape", key: "Escape", ctrlKey: false });
  assert.equal(picker.querySelectorAll(".kb-next")[0].text, "Ctrl + A");
  record.onclick();
  record.onkeydown({ ...event, code: "Escape", key: "Escape" });
  let prevented = false;
  save.onkeydown({ key: "Enter", repeat: true, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  save.onclick();
  assert.deepEqual(chosen, [0xa8, 0x104, 0x129]);
  const draft = run('keyPicker({ current: 4, title: "宏", basicOnly: true, onPick: pick })');
  draft.querySelectorAll(".kb-code").find(b => b.dataset.code == a.code).onclick();
  assert.deepEqual(chosen, [0xa8, 0x104, 0x129, 4]);
});

test("knob UI confirms exact writes, reloads both models, preserves conflicts and explicitly forces restore", async () => {
  const { run, context, kb } = renderer("darwin");
  const actions = [], confirmations = [];
  let allow = false, result = {};
  Object.assign(context, { confirm: msg => { confirmations.push(msg); return allow; },
    api: async (method, route, body) => { actions.push([method, route, JSON.parse(JSON.stringify(body))]); return result; },
    toast() {}, loadKeyboard: async force => actions.push(["keyboard", force]), loadKnobs: async () => actions.push(["knobs"]) });
  kb.layer = 1;
  kb.state = { encoders: [[], [{ cw: 4 }, { cw: 4 }]] };
  const gestures = Object.fromEntries(["cw", "ccw", "press", "hold_cw", "hold_ccw"].map(k => [k, { action: "default" }]));
  kb.knobs = {
    config: { enabled: true, screen: gestures, volume: { ...gestures, cw: { action: "run", target: "Safari.app" } } },
    catalog: { knobs: [{ id: "volume", label: "音量旋钮" }], gestures: [{ id: "cw", label: "顺时针" }], actions: [] },
    status: { pc_input: false, capabilities: { platform: "darwin", volume_turns: true, suppress_media: true },
      hook_error: "permission_denied", via_enhanced: { status: "inactive" } },
  };
  const draw = () => { const tree = new Element("root"); tree.append(...run("renderKnobs()")); return tree; };
  const button = (tree, text) => [...tree.nodes()].find(e => e.tag === "button" && e.text.startsWith(text));
  let tree = draw();
  assert.doesNotMatch(tree.text, /仅支持 Windows/);
  for (const text of ["VIA 增强旋钮模式", "非独占", "开启输入监控", "开启辅助功能", "实验性系统媒体键拦截"])
    assert.ok(tree.text.includes(text), text);
  assert.equal(button(tree, "启用 VIA 增强模式").disabled, true);
  assert.match(tree.text, /启用需要 Neos75Helper/);
  kb.knobs.status.capabilities.helper_ready = true;
  tree = draw();
  const card = [...tree.nodes()].find(e => e.tag === "section");
  const press = [...card.nodes()].find(e => e.type === "checkbox");
  assert.equal(press.checked, false);
  const enable = button(tree, "启用 VIA 增强模式");
  assert.equal(enable.disabled, false);
  await enable.onclick();
  assert.deepEqual(actions, []);
  assert.doesNotMatch(confirmations[0], /F15/);
  allow = true;
  press.checked = true;
  const slots = [{ slot: "cw", original_desc: { label: "Vol+" }, sentinel_desc: { label: "F13" } }];
  result = { active: true, layer: 1, status: "active", include_press: true, slots };
  await enable.onclick();
  assert.match(confirmations.at(-1), /Fn 层（1）[\s\S]*顺时针、逆时针及按下分配 F13 至 F20/);
  assert.deepEqual(actions.splice(0), [["POST", "/api/keyboard/via/knob-enhance/enable", { layer: 1, include_press: true }],
    ["knobs"], ["keyboard", true]]);
  kb.knobs.status.capabilities.helper_ready = false;
  tree = draw();
  assert.equal(button(tree, "一键安全还原").disabled, false);
  assert.match(tree.text, /Vol\+ → F13/);
  assert.ok([...tree.nodes()].some(e => e.type === "checkbox" && e.checked && e.disabled));
  result = { status: "conflict", layer: 1, slots, conflicts: ["cw"] };
  await button(tree, "一键安全还原").onclick();
  assert.deepEqual(actions.splice(0), [["POST", "/api/keyboard/via/knob-enhance/restore", {}], ["knobs"], ["keyboard", true]]);
  tree = draw();
  assert.match(tree.text, /已保留手动修改的槽位：顺时针/);
  allow = false;
  await button(tree, "强制恢复原值").onclick();
  assert.deepEqual(actions, []);
  allow = true;
  result = { status: "inactive" };
  await button(tree, "强制恢复原值").onclick();
  assert.deepEqual(actions[0], ["POST", "/api/keyboard/via/knob-enhance/restore", { force: true }]);
  kb.knobs.status.via_enhanced = { status: "pending", layer: 1, slots };
  assert.ok(button(draw(), "一键安全还原"));
  delete kb.knobs.status.capabilities;
  context.window.neos.platform = "win32";
  kb.knobs.status.pc_input = true;
  delete kb.knobs.status.via_enhanced;
  assert.doesNotMatch(draw().text, /VIA 增强旋钮模式/);
  assert.ok(run('supportsGesture(knobCapabilities(KB.knobs.status), "volume", "press")'));
});

test("settings shows separate permission and provider states and routes every pane", async () => {
  const html = read("app/renderer/index.html").split('class="view" data-view="settings"')[1].split("<!-- common")[0];
  for (const id of ["s-mac-panel", "s-mac-refresh", "s-mac-perms"]) assert.ok(html.includes(`id="${id}"`));
  assert.match(html, /class="[^"]*hidden" id="s-mac-panel"/);
  const { context, run, list, hintBar } = renderer("darwin"), panes = [];
  context.window.neos.openSystemSettings = async pane => { panes.push(pane); return { ok: true }; };
  context.probe = { helperReady: true, knobHelper: true, coreAudioTapSupported: true, permissions: probe.permissions };
  run('S.view = "settings"; macProbe = probe; S.status = {providers:{audio:{state:"idle"}}}; renderMacPermissions()');
  assert.equal(list.children.length, 4);
  assert.match(list.children[0].text, /首次使用时由系统提示.*待机/);
  assert.match(list.children[1].text, /已授权.*固件转动免权限/);
  assert.match(list.children[2].text, /未授权/);
  run('S.status.providers.audio.state = "running"; renderMacPermissions()');
  assert.match(list.children[0].text, /已授权.*系统音频采集中/);
  run('S.pages = [{name:"custom_32band_meter"}]; S.status.providers.audio.state = "permission_denied"; renderMacScreenHint()');
  assert.equal(hintBar.classList.contains("hidden"), false);
  assert.match(hintBar.text, /系统音频采集.*实时音频/);
  assert.doesNotMatch(hintBar.text, /Hi-Fi 播放器|24 段/);
  run('macProbe = {helperReady:false}; S.status = null; renderMacPermissions()');
  assert.match(list.text, /状态未知.*Helper 未就绪/);
  for (const row of list.children) await row.children.at(-1).onclick();
  assert.deepEqual(panes, ["audio_capture", "input_monitoring", "accessibility", "automation"]);
});

test("FAQ and diagnostics cover the native macOS backends", () => {
  const { run } = renderer("darwin");
  const faq = run('FAQ_ITEMS.find(i => i.id === "macos").points.join(" ")');
  for (const term of ["DFU", "无损还原", "Electron", "GPU", "14.2", "24 段", "Apple Music / Spotify",
    "/api/media/now-playing", "VIA 增强", "xattr -cr", "macOS 系统权限"]) assert.ok(faq.includes(term), term);
  const report = run('buildDiagnosticReport({status:{render_backend:"electron", providers:{audio:{backend:"core_audio_tap",state:"running"},media:{source:"external",state:"ok"},mac_helper_ready:false}}})');
  for (const line of ["渲染后端: electron", "音频: core_audio_tap | 状态: running", "媒体来源: external | 状态: ok", "macOS Helper: 未就绪"])
    assert.ok(report.includes(line), line);
  assert.doesNotMatch(run("buildDiagnosticReport({})"), /渲染后端|macOS Helper/);
});

test("setup.sh uses LF and parses as a shell script", () => {
  assert.doesNotMatch(read("setup.sh"), /\r/);
  if (process.platform !== "win32") {
    fs.accessSync(path.join(root, "setup.sh"), fs.constants.X_OK);
    execFileSync("bash", ["-n", "setup.sh"], { cwd: root });
  }
});

test("setup probes HID only with clear ownership records in both data directories", { skip: process.platform === "win32" }, t => {
  const dir = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "neos75-setup-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const home = path.join(dir, "profile"), override = path.join(dir, "override");
  const defaultDir = process.platform === "darwin" ? path.join(home, "Library/Application Support/neos75screen")
    : path.join(home, ".config/neos75screen");
  const bin = path.join(dir, "sdk/.venv/bin");
  for (const d of [bin, override, defaultDir]) fs.mkdirSync(d, { recursive: true });
  fs.symlinkSync(path.join(root, "tools"), path.join(dir, "tools"), "dir");
  fs.writeFileSync(path.join(bin, "neos75"), '#!/bin/sh\necho DIRECT\n', { mode: 0o755 });
  fs.writeFileSync(path.join(bin, "neos75ctl"), '#!/bin/sh\nexit 3\n', { mode: 0o755 });
  const script = read("setup.sh").slice(read("setup.sh").indexOf('if [ "$skip_device" = false ]'));
  const run = () => execFileSync("sh", ["-c", 'set -eu\nskip_device=false\npy=python3\n' + script], {
    cwd: dir, env: { ...process.env, HOME: home, APPDATA: "", NEOS75_HOME: override }, encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  for (const d of [override, defaultDir]) {
    for (const [file, data] of [
      ["service.json", { pid: process.pid }], ["service.json", "corrupt"],
      ["flashing.lock", { pid: process.pid }], ["reboot_silence.json", { until: Date.now() / 1000 + 60 }],
    ]) {
      const marker = path.join(d, file);
      fs.writeFileSync(marker, typeof data === "string" ? data : JSON.stringify(data));
      assert.doesNotMatch(run(), /DIRECT/);
      fs.unlinkSync(marker);
    }
  }
  assert.match(run(), /DIRECT/);
});

test("screen preview action bar renders declared widget actions, dispatches POST /api/screen/action, and hides cleanly", async () => {
  const { context, run } = renderer("win32");
  const nodes = new Map();
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element("div"));
    return nodes.get(selector);
  };
  context.document.querySelector = get;

  const calls = [];
  context.api = async (method, route, body) => {
    calls.push([method, route, body === undefined ? undefined : JSON.parse(JSON.stringify(body))]);
    return { ok: true, dispatched: true };
  };
  context.toast = () => {};

  const state = run("S");
  state.widgets = [
    {
      name: "neos_pomodoro",
      actions: [
        { id: "toggle", label: "开始 / 暂停", triggers: ["screen:primary", "knob:screen_press"] },
        { id: "reset", label: "重置", triggers: ["screen:secondary"] },
        { id: "dec", label: "− 时长", triggers: ["screen:prev"] },
        { id: "inc", label: "+ 时长", triggers: ["screen:next"] },
        { id: "skip", label: "下一阶段", triggers: ["screen:up"] },
      ],
      options: [],
    },
    { name: "neos_clock", actions: [], options: [] },
  ];
  state.pages = [
    { name: "neos_pomodoro", entry: "neos_pomodoro", options: {} },
    { name: "neos_clock", entry: "neos_clock", options: {} },
  ];
  state.status = { runner: { state: "running", visible: true, page_index: 0 } };

  run("renderScreenActions()");
  const host = get("#screen-actions");
  assert.equal(host.classList.contains("hidden"), false);
  const buttons = () => host.querySelectorAll("button");
  assert.deepEqual(buttons().map(b => b.text), ["开始 / 暂停", "重置", "− 时长", "+ 时长", "下一阶段"]);
  assert.ok(buttons()[0].classList.contains("screen-action-main"));
  assert.equal(buttons()[1].classList.contains("screen-action-main"), false);

  // Repeated ticks must not rebuild DOM or thrash focus.
  const firstRef = buttons()[0];
  run("renderScreenActions()");
  assert.equal(buttons()[0], firstRef);

  // Clicking action buttons dispatches POST /api/screen/action with the action id.
  buttons()[0].onclick();
  buttons()[3].onclick();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls, [
    ["POST", "/api/screen/action", { action: "toggle" }],
    ["POST", "/api/screen/action", { action: "inc" }],
  ]);

  // Switching to a page without actions hides and empties the bar.
  state.status.runner.page_index = 1;
  run("renderScreenActions()");
  assert.equal(host.classList.contains("hidden"), true);
  assert.equal(host.children.length, 0);

  // Returning to an interactive page restores buttons; stock/hidden or stopped runner hides again.
  state.status.runner.page_index = 0;
  run("renderScreenActions()");
  assert.equal(host.classList.contains("hidden"), false);
  assert.equal(buttons().length, 5);

  state.status.runner.visible = false;
  run("renderScreenActions()");
  assert.equal(host.classList.contains("hidden"), true);
  assert.equal(host.children.length, 0);

  state.status.runner.visible = true;
  state.status.runner.state = "stopped";
  run("renderScreenActions()");
  assert.equal(host.classList.contains("hidden"), true);
  assert.equal(host.children.length, 0);
});

test("keyboard picker and knob editor render 屏幕控制 keycodes and 屏幕 actions with friendly labels", () => {
  const { run, kb } = renderer("win32");
  const screenKeys = [
    { code: 0x6b, label: "屏确认", name: "屏幕确认（F16）" },
    { code: 0x6c, label: "屏返回", name: "屏幕返回（F17）" },
    { code: 0x6d, label: "屏−", name: "屏幕上一项（F18）" },
    { code: 0x6e, label: "屏+", name: "屏幕下一项（F19）" },
    { code: 0x6f, label: "屏↑", name: "屏幕 ↑（F20）" },
    { code: 0x70, label: "屏↓", name: "屏幕 ↓（F21）" },
    { code: 0x71, label: "屏←", name: "屏幕 ←（F22）" },
    { code: 0x72, label: "屏→", name: "屏幕 →（F23）" },
  ];
  kb.state = {
    layers: 1,
    keymap: [Array.from({ length: 7 }, () => Array(15).fill(0))],
    encoders: [[{ cw: 0xa9, ccw: 0xaa, press: 0xa8 }, { cw: 0x7e0f, ccw: 0x7e10, press: 0x6b }]],
    names: {},
  };
  kb.state.keymap[0][5][8] = 0x6b;
  kb.catalog = {
    keycodes: [
      { group: "常用", keys: [{ code: 0, label: "", name: "无" }] },
      { group: "屏幕控制", keys: screenKeys },
      { group: "功能键", keys: [{ code: 0x6b, label: "F16", name: "F16" }] },
    ],
  };
  kb.codeMap = new Map();
  for (const g of kb.catalog.keycodes) {
    for (const k of g.keys) if (!kb.codeMap.has(k.code)) kb.codeMap.set(k.code, k);
  }
  kb.pickerGroup = "屏幕控制";

  const picker = run('keyPicker({ current: 0x6b, title: "基础层", confirm: true, onPick() {} })');
  const codeBtns = picker.querySelectorAll(".kb-code");
  assert.deepEqual(codeBtns.map(b => b.text), screenKeys.map(k => k.name));
  assert.equal(run("describe(0x6b).label"), "屏确认");
  assert.equal(run("bindingName(0x6b)"), "屏幕确认（F16）");

  const gestures = Object.fromEntries(["cw", "ccw", "press", "hold_cw", "hold_ccw"].map(k => [k, { action: "default" }]));
  kb.knobs = {
    config: { enabled: true, screen: { ...gestures, press: { action: "screen_primary" } }, volume: gestures },
    catalog: {
      knobs: [{ id: "screen", label: "屏幕旋钮" }],
      gestures: [{ id: "press", label: "按下" }],
      default: { "screen.press": "打开计算器" },
      actions: [
        { id: "default", label: "原厂功能", group: "基本", needs: null },
        { id: "page_next", label: "屏幕下一页", group: "屏幕", needs: null },
        { id: "screen_primary", label: "屏幕确认", group: "屏幕", needs: null },
        { id: "screen_secondary", label: "屏幕返回", group: "屏幕", needs: null },
      ],
    },
    status: { pc_input: true, capabilities: { platform: "win32", screen_turn: true, screen_press: true, post_shortcut: true } },
  };
  kb.target = { kind: "knob", knob: "screen", gesture: "press", tab: "pc" };
  const tree = new Element("root");
  tree.append(...run("renderKnobs()"));
  assert.match(tree.text, /屏幕确认/);
  assert.match(tree.text, /屏幕返回/);
});

test("screen preview action buttons wire native popover='hint' tooltips and update bindings in place", () => {
  const { context, run, kb } = renderer("win32");
  vm.runInContext(read("app/renderer/bindings.js"), context);
  const nodes = new Map();
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element("div"));
    return nodes.get(selector);
  };
  context.document.querySelector = get;

  // Simulate Electron 45 native interestfor support
  function MockButton() {}
  MockButton.prototype.interestForElement = null;
  context.HTMLButtonElement = MockButton;

  const state = run("S");
  state.widgets = [{
    name: "neos_pomodoro",
    actions: [
      { id: "toggle", label: "开始 / 暂停", triggers: ["screen:primary"] },
      { id: "dec", label: "− 时长", triggers: ["screen:prev", "screen:left"] },
    ],
    options: [],
  }];
  state.pages = [{ name: "neos_pomodoro", entry: "neos_pomodoro", options: {} }];
  state.status = { runner: { state: "running", visible: true, page_index: 0 } };

  // Initially loading VIA state
  kb.loading = Promise.resolve();
  run("renderScreenActions()");
  const host = get("#screen-actions");
  const btns = host.querySelectorAll("button");
  const tips = host.querySelectorAll(".screen-action-tip");
  assert.equal(btns.length, 2);
  assert.equal(tips.length, 2);
  assert.equal(btns[0].interestfor, tips[0].id);
  assert.equal(btns[0]["aria-describedby"], tips[0].id);
  assert.equal(tips[0].popover, "hint");
  assert.equal(tips[0].role, "tooltip");
  assert.ok(!btns[0].title, "native interestfor must not set duplicate OS title tooltip");
  assert.match(tips[0].text, /正在读取键盘键位/);

  // Once VIA state loads with Fn preset, tooltips update in place without replacing button nodes
  const firstBtnRef = btns[0];
  kb.loading = null;
  const map = Array.from({ length: 2 }, () => Array.from({ length: 7 }, () => Array(15).fill(1)));
  map[0][5][7] = 0x5221;
  map[1][5][9] = 0x6b;
  map[1][4][8] = 0x71;
  const encoders = [
    [{ cw: 0xa9, ccw: 0xaa, press: 0xa8 }, { cw: 0x7e0f, ccw: 0x7e10, press: 0xb2 }],
    [{ cw: 1, ccw: 1, press: 1 }, { cw: 0x6e, ccw: 0x6d, press: 0x6c }],
  ];
  kb.state = { keymap: map, encoders, tap_dances: [] };
  run("renderScreenActions()");
  assert.equal(host.querySelectorAll("button")[0], firstBtnRef, "button DOM node must stay stable during live binding refresh");
  assert.deepEqual(tips[0].querySelectorAll("kbd").map(k => k.text), ["Fn", "圆键"]);
  assert.deepEqual(tips[1].querySelectorAll("kbd").map(k => k.text), ["Fn", "屏幕旋钮逆转", "Fn", ","]);
  assert.match(tips[1].text, /或/);

  // Without native interestForElement, graceful title fallback is populated
  delete MockButton.prototype.interestForElement;
  run("renderScreenActions()");
  assert.equal(firstBtnRef.title, "当前绑定键位：Fn + 圆键");
  assert.equal(btns[1].title, "当前绑定键位：Fn + 屏幕旋钮逆转 或 Fn + ,");
});

test("macOS hide-from-Dock setting is mac-only, enabled by default, and syncs with closeToTray state", () => {
  const html = read("app/renderer/index.html");
  const css = read("app/renderer/styles.css");
  assert.match(html, /class="setting mac-only" id="s-hide-dock-row"/);
  assert.match(html, /<input type="checkbox" id="s-hide-dock" role="switch" aria-describedby="s-hide-dock-desc" checked>/);
  assert.match(css, /:root:not\(\.darwin\)\s+\.mac-only\s*\{\s*display:\s*none;\s*\}/);

  const { context, run } = renderer("darwin");
  const input = new Element("input");
  const desc = new Element("div");
  context.document.querySelector = sel => (sel === "#s-hide-dock" ? input : sel === "#s-hide-dock-desc" ? desc : null);
  const state = run("S");

  // Default (unset) is enabled when closeToTray is true.
  state.appSettings = { closeToTray: true };
  run("syncHideDockControl()");
  assert.equal(input.disabled, false);
  assert.equal(input.checked, true);
  assert.match(desc.textContent, /菜单栏/);

  // Explicit false disables hide-from-Dock while remaining interactive.
  state.appSettings = { closeToTray: true, hideDockWhenClosed: false };
  run("syncHideDockControl()");
  assert.equal(input.disabled, false);
  assert.equal(input.checked, false);

  // Turning off closeToTray disables and unchecks the switch while preserving the stored preference.
  state.appSettings = { closeToTray: true, hideDockWhenClosed: true };
  run("syncHideDockControl()");
  state.appSettings = { closeToTray: false, hideDockWhenClosed: true };
  run("syncHideDockControl()");
  assert.equal(input.disabled, true);
  assert.equal(input.checked, false);
  assert.match(desc.textContent, /隐藏到托盘/);

  // Re-enabling closeToTray restores the saved preference immediately.
  state.appSettings = { closeToTray: true, hideDockWhenClosed: true };
  run("syncHideDockControl()");
  assert.equal(input.disabled, false);
  assert.equal(input.checked, true);
});

test("macOS floating guide passes skipTransformProcessType when Dock is hidden", async t => {
  const workspaceCalls = [];
  class FakeBrowserWindow {
    constructor() {
      this.destroyed = false;
      this.events = new Map();
      this.webContents = { mainFrame: { id: 1 }, send() {}, startDrag() {} };
    }
    setAlwaysOnTop() {}
    setVisibleOnAllWorkspaces(visible, opts) { workspaceCalls.push([visible, opts]); }
    getSize() { return [356, 592]; }
    setPosition() {}
    isDestroyed() { return this.destroyed; }
    isVisible() { return false; }
    showInactive() {}
    setBackgroundColor() {}
    on(evt, cb) { this.events.set(evt, cb); }
    once(evt, cb) { this.events.set(evt, cb); }
    async loadFile() {}
    close() { this.destroyed = true; }
  }
  const fakeIcon = { isEmpty: () => false, resize: () => fakeIcon };
  const controller = createMacGuideController({
    BrowserWindow: FakeBrowserWindow,
    ipcMain: { handle() {}, on() {} },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }),
    },
    app: { isPackaged: false, relaunch() {}, quit() {} },
    nativeImage: { createFromPath: () => fakeIcon },
    shell: { showItemInFolder() {} },
    platform: {
      isDockHidden: () => true,
      requestSystemPermission: async () => ({ ok: true, granted: false, openedSettings: true }),
      platformCapabilities: async () => ({ platform: "darwin", helperReady: true, permissions: { accessibility: false } }),
      openSystemSettings: async () => ({ ok: true }),
    },
    appDir: path.join(root, "app"),
    execPath: "/tmp/electron",
    getPaths: () => ({ repo: root, resourcesPath: root, packaged: false }),
    getTheme: () => ({ id: "hades", bg: "#08090b" }),
  });
  t.after(() => controller.close());
  await controller.open("accessibility");
  assert.deepEqual(workspaceCalls, [[true, { visibleOnFullScreen: true, skipTransformProcessType: true }]]);
});
