"use strict";

const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const { createPlatformAdapter } = require("../app/main/platform");
const { loadMain } = require("./main-harness");

test("Windows chrome, foreground, tray and login registration use the Windows adapter", () => {
  const login = [], reg = [], focus = [];
  const deps = {
    appDir: "/repo/app", execPath: "Neos75Screen.exe", iconImage: size => ({ size }),
    execFileSync(command, args) { reg.push([command, ...args]); return "electron " + path.join("/repo", "app"); },
    app: {
      isPackaged: true, setLoginItemSettings: x => login.push(x), getLoginItemSettings: x => x,
    },
  };
  const platform = createPlatformAdapter("win32", deps);
  const chrome = { overlay: "black", symbol: "white" };
  const options = platform.windowChromeOptions(chrome);
  assert.equal(options.titleBarStyle, "hidden");
  platform.applyTitleBarTheme({ setTitleBarOverlay: o => assert.deepEqual(o, options.titleBarOverlay) }, chrome);
  platform.bringWindowToFront({ setAlwaysOnTop: flag => focus.push(flag), focus: () => focus.push("focus") });
  assert.deepEqual(focus, [true, "focus", false]);
  assert.deepEqual(platform.trayIcon(), { size: 32 });
  const tray = new EventEmitter();
  platform.bindTray(tray, () => focus.push("open"));
  tray.emit("click");
  assert.equal(focus.at(-1), "open");
  platform.adoptDevAutostart("/repo");
  platform.setAutostart(false);
  const opts = { path: deps.execPath, args: ["--hidden"] };
  assert.deepEqual(login, [{ openAtLogin: true, ...opts }, { openAtLogin: false, ...opts }]);
  assert.deepEqual(platform.loginItemSettings(), opts);
  assert.deepEqual(reg.map(([cmd, op]) => [cmd, op]), [["reg", "query"], ["reg", "delete"]]);
  deps.app.isPackaged = false;
  assert.deepEqual(createPlatformAdapter("win32", deps).loginItemSettings().args, [deps.appDir, "--hidden"]);
});

test("macOS installs native editing, window and quit roles, and derives an 18-point transparent ring", t => {
  const h = loadMain({ platform: "darwin", isPackaged: true });
  t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
  const paths = {}, logins = [], menu = [], template = { setTemplateImage(v) { this.template = v; } };
  const app = {
    ...h.electron.app, setPath: (key, value) => { paths[key] = value; }, setLoginItemSettings: x => logins.push(x),
  };
  const deps = {
    app, appDir: "/app",
    Menu: { buildFromTemplate: x => x, setApplicationMenu: x => menu.push(...x) },
    nativeImage: {
      createFromPath(source) {
        assert.equal(path.basename(source), "ring.png");
        return { resize({ width, height }) {
          const bitmap = Buffer.alloc(width * height * 4);
          bitmap.set([10, 10, 12, 255, 150, 150, 150, 255, 0, 0, 0, 0]);
          return { toBitmap: () => bitmap };
        } };
      },
      createFromBitmap(bitmap, { width, height, scaleFactor }) {
        assert.deepEqual([width / scaleFactor, height / scaleFactor], [18, 18]);
        assert.deepEqual([...bitmap.subarray(0, 12)], [0, 0, 0, 0, 0, 0, 0, 255, 0, 0, 0, 0]);
        return template;
      },
    },
  };
  const p = createPlatformAdapter("darwin", deps);
  assert.deepEqual(p.windowChromeOptions({}), { titleBarStyle: "hiddenInset", trafficLightPosition: { x: 14, y: 20 } });
  p.configurePaths(h.appDataDir, h.tempDir);
  assert.deepEqual(paths, { userData: h.appDataDir, sessionData: path.join(h.tempDir, "electron") });
  assert.ok(fs.statSync(paths.sessionData).isDirectory());
  let opened = 0;
  p.onActivate(() => opened++);
  h.appEvents.get("activate")();
  assert.equal(opened, 1);
  p.setAutostart(true);
  assert.deepEqual(logins, [{ openAtLogin: true }]);
  assert.equal(p.trayIcon().template, true);
  const tray = new EventEmitter();
  p.bindTray(tray, () => opened++);
  assert.equal(tray.listenerCount("click"), 0);
  p.installApplicationMenu();
  assert.deepEqual(menu.map(item => item.label), ["Neos75 屏幕", "编辑", "窗口"]);
  const roles = Object.fromEntries(menu.flatMap(group => group.submenu.filter(item => item.role)
    .map(item => [item.role, item.accelerator])));
  assert.deepEqual(roles, {
    about: undefined, hide: undefined, quit: "Cmd+Q", undo: "Cmd+Z", redo: "Cmd+Shift+Z",
    cut: "Cmd+X", copy: "Cmd+C", paste: "Cmd+V", selectAll: "Cmd+A", minimize: "Cmd+M", close: "Cmd+W",
  });
});

test("power monitor forwards events with the live service token and skips shots and stopped services", async t => {
  for (const shots of [false, true]) {
    const h = loadMain({ singleInstance: true, argv: shots ? ["--shots=test"] : [] });
    t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
    const sent = [];
    let finishSuspend;
    const suspended = new Promise(resolve => { finishSuspend = resolve; });
    h.context.__request = async (port, method, route, token, body) => {
      sent.push([port, method, route, token, body]);
      if (body.event === "suspend") await suspended;
    };
    vm.runInContext(`
      readAppSettings = () => ({ autoCheckUpdates: false });
      ensureService = async () => ({ pid: process.pid, port: 1, token: "only-this-service" });
      request = __request;
      takeShots = async () => {};
    `, h.context);
    h.resolveReady();
    await new Promise(resolve => setImmediate(resolve));
    const monitor = h.electron.powerMonitor;
    assert.equal(monitor.listenerCount("suspend"), Number(!shots));
    for (const event of ["suspend", "resume"]) monitor.emit(event);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(sent.length, Number(!shots));
    finishSuspend();
    await new Promise(resolve => setImmediate(resolve));
    vm.runInContext("service = null;", h.context);
    monitor.emit("suspend");
    assert.deepEqual(JSON.parse(JSON.stringify(sent)), (shots ? [] : ["suspend", "resume"]).map(
      event => [1, "POST", "/api/system/power", "only-this-service", { event }]));
  }
});

for (const ending of ["done", "error", "exit", "spawn error", "spawn throws"]) {
  test(`flash power blocker is acquired once and released on ${ending}`, t => {
    const calls = [];
    const proc = Object.assign(new EventEmitter(), { stdout: new EventEmitter() });
    const h = loadMain({
      singleInstance: true,
      spawnFn() {
        if (ending === "spawn throws") throw new Error("synthetic spawn failure");
        return proc;
      },
      electronOverrides: { powerSaveBlocker: {
        start: kind => { calls.push(kind); return 0; }, stop: id => calls.push(id),
      } },
    });
    t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
    const start = () => vm.runInContext('startFirmwareJob({ mode: "patch" })', h.context);
    assert.equal(start().ok, ending !== "spawn throws");
    if (ending !== "spawn throws") {
      assert.equal(start().ok, false);
      assert.deepEqual(calls, ["prevent-app-suspension"]);
      if (ending === "done" || ending === "error") {
        proc.stdout.emit("data", Buffer.from('{"type":"progress","phase":"trial","percent":0}\n'));
        assert.equal(vm.runInContext("cancelFirmwareJob().ok", h.context), false);
        proc.stdout.emit("data", Buffer.from(JSON.stringify({ type: ending }) + "\n"));
        assert.equal(vm.runInContext("flasherState.writing", h.context), true);
        assert.deepEqual(calls, ["prevent-app-suspension"], "protect the service restart after the result");
      }
      if (ending === "spawn error") proc.emit("error", new Error("synthetic error"));
      else proc.emit("exit", ending === "done" ? 0 : 1);
      proc.emit("close", ending === "done" ? 0 : 1);
    }
    assert.deepEqual(calls, ["prevent-app-suspension", 0]);
  });
}

test("the native quit path keeps the app alive during a protected write", t => {
  const h = loadMain({ platform: "darwin", singleInstance: true });
  t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
  vm.runInContext("flasherState.writing = true", h.context);
  let prevented = false;
  h.appEvents.get("before-quit")({ preventDefault() { prevented = true; } });
  assert.ok(prevented);
  assert.equal(vm.runInContext("quitting", h.context), false);
  assert.deepEqual(h.exits, []);
});

test("macOS adapter hides and shows Dock with 1100ms cooldown and in-flight show protection", async t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const calls = [];
  let visible = true;
  let resolveShow = null;
  const dock = {
    isVisible: () => visible,
    hide() { visible = false; calls.push("hide"); },
    show() {
      calls.push("show");
      return new Promise(resolve => {
        resolveShow = () => { visible = true; resolve(); };
      });
    },
  };
  const darwin = createPlatformAdapter("darwin", { app: { isPackaged: true, dock } });
  const win32 = createPlatformAdapter("win32", { app: { isPackaged: true }, execPath: "a", appDir: "b" });

  // Windows adapter is a no-op.
  assert.equal(win32.setDockVisible(false), null);
  assert.equal(win32.isDockHidden(), false);

  // Already visible is a no-op.
  assert.equal(darwin.isDockHidden(), false);
  assert.equal(darwin.setDockVisible(true), null);
  assert.deepEqual(calls, []);

  // First hide runs immediately; redundant hide is a no-op.
  assert.equal(darwin.setDockVisible(false), null);
  assert.equal(darwin.isDockHidden(), true);
  assert.equal(darwin.setDockVisible(false), null);
  assert.deepEqual(calls, ["hide"]);

  // Reopen within 1s calls dock.show(); closing again while show() is in flight waits for show() + cooldown.
  t.mock.timers.tick(300);
  const shown = darwin.setDockVisible(true);
  assert.ok(shown && typeof shown.then === "function");
  assert.equal(darwin.isDockHidden(), false);
  assert.deepEqual(calls, ["hide", "show"]);

  // Window closes again before show() resolves.
  darwin.setDockVisible(false);
  assert.equal(darwin.isDockHidden(), true);
  assert.deepEqual(calls, ["hide", "show"]);

  // show() resolves at t=400ms; hide must wait until t=1100ms (700ms remaining).
  t.mock.timers.tick(100);
  resolveShow();
  await shown;
  assert.deepEqual(calls, ["hide", "show"]);

  t.mock.timers.tick(699);
  assert.deepEqual(calls, ["hide", "show"]);
  t.mock.timers.tick(1);
  assert.deepEqual(calls, ["hide", "show", "hide"]);
  assert.equal(visible, false);

  // Reopening before a deferred hide fires cancels the timer.
  t.mock.timers.tick(200);
  const shown2 = darwin.setDockVisible(true);
  resolveShow();
  await shown2;
  darwin.setDockVisible(false);
  t.mock.timers.tick(400);
  const shown3 = darwin.setDockVisible(true);
  assert.equal(shown3, null); // still visible while hide was deferred
  t.mock.timers.tick(1000);
  assert.deepEqual(calls, ["hide", "show", "hide", "show"]);
  assert.equal(visible, true);
});

test("macOS main process hides Dock when window closes, restores on reopen, and honors silent login launch", async t => {
  const makeDock = () => {
    const events = [];
    let visible = true;
    let pendingShow = null;
    const dock = {
      isVisible: () => visible,
      hide() { visible = false; events.push("hide"); },
      show() {
        events.push("show");
        return new Promise(resolve => { pendingShow = () => { visible = true; resolve(); }; });
      },
    };
    return { dock, events, finishShow: () => { const fn = pendingShow; pendingShow = null; fn?.(); }, isVisible: () => visible };
  };

  const runCase = async ({ argv = [], savedSettings = null }) => {
    const d = makeDock();
    const h = loadMain({
      platform: "darwin",
      singleInstance: true,
      argv,
      beforeRun({ appDataDir, electron }) {
        electron.app.dock = d.dock;
        if (savedSettings) {
          const dir = path.join(appDataDir, "neos75screen");
          fs.mkdirSync(dir, { recursive: true });
          fs.writeFileSync(path.join(dir, "app.json"), JSON.stringify(savedSettings));
        }
      },
    });
    t.after(() => fs.rmSync(h.tempRoot, { recursive: true, force: true }));
    vm.runInContext(`
      ensureService = async () => ({ pid: process.pid, port: 1, token: "tok" });
    `, h.context);
    return { h, d };
  };

  // Normal launch: defaults to hideDockWhenClosed=true, stays visible while open, hides on close, restores on reopen.
  const { h, d } = await runCase({});
  assert.deepEqual(d.events, []);
  h.resolveReady();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  assert.equal(h.handlers.get("app-settings")().hideDockWhenClosed, true);
  assert.deepEqual(d.events, []);

  // Closing window hides Dock by default.
  h.winEvents.get("close")({ preventDefault() {} });
  h.winEvents.get("closed")();
  assert.deepEqual(d.events, ["hide"]);

  // Reopening window via showWindow restores Dock and brings window to front once dock.show() resolves.
  const actionsBefore = h.winActions.length;
  vm.runInContext("showWindow()", h.context);
  assert.deepEqual(d.events, ["hide", "show"]);
  d.finishShow();
  await new Promise(r => setImmediate(r));
  const reopenedActions = h.winActions.slice(actionsBefore);
  assert.ok(reopenedActions.filter(a => a === "app.focus").length >= 2);

  // Turning off hideDockWhenClosed persists false in app.json and keeps Dock visible on window close.
  const turnedOff = h.handlers.get("set-app-settings")(null, { hideDockWhenClosed: false });
  assert.equal(turnedOff.hideDockWhenClosed, false);
  assert.equal(h.handlers.get("app-settings")().hideDockWhenClosed, false);
  const savedOff = JSON.parse(fs.readFileSync(path.join(h.appDataDir, "neos75screen", "app.json"), "utf8"));
  assert.equal(savedOff.hideDockWhenClosed, false);
  h.winEvents.get("close")({ preventDefault() {} });
  h.winEvents.get("closed")();
  assert.deepEqual(d.events, ["hide", "show"]);

  // Reopening and re-enabling keeps Dock visible while window stays open; quitting must not call dock.hide().
  vm.runInContext("showWindow()", h.context);
  const turnedOn = h.handlers.get("set-app-settings")(null, { hideDockWhenClosed: true });
  assert.equal(turnedOn.hideDockWhenClosed, true);
  assert.deepEqual(d.events, ["hide", "show"]);
  h.appEvents.get("before-quit")({ preventDefault() {} });
  h.winEvents.get("closed")();
  assert.deepEqual(d.events, ["hide", "show"]);

  // Silent --hidden startup hides Dock by default before whenReady() resolves (no startup bounce) and keeps it hidden after ready.
  const { h: hHidden, d: dHidden } = await runCase({
    argv: ["--hidden"],
  });
  assert.deepEqual(dHidden.events, ["hide"]);
  hHidden.resolveReady();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(hHidden.winActions.includes("createWindow"), false);
  assert.deepEqual(dHidden.events, ["hide"]);

  // Opening from tray/activate restores Dock and creates window.
  vm.runInContext("showWindow()", hHidden.context);
  assert.deepEqual(dHidden.events, ["hide", "show"]);
  assert.equal(hHidden.winActions.includes("createWindow"), true);

  // Silent --hidden startup with hideDockWhenClosed=false keeps Dock visible.
  const { h: hHiddenKeep, d: dHiddenKeep } = await runCase({
    argv: ["--hidden"],
    savedSettings: { closeToTray: true, hideDockWhenClosed: false, autoCheckUpdates: false },
  });
  assert.deepEqual(dHiddenKeep.events, []);
  hHiddenKeep.resolveReady();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.deepEqual(dHiddenKeep.events, []);
});
