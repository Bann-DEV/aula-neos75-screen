const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function createFakeAutoUpdater() {
  class FakeCancellationToken {
    constructor() {
      this.cancelled = false;
      this._listeners = [];
    }
    onCancel(fn) {
      this._listeners.push(fn);
    }
    cancel() {
      if (this.cancelled) return;
      this.cancelled = true;
      for (const fn of this._listeners) fn();
    }
  }
  const emitter = new EventEmitter();
  const calls = {
    checkForUpdates: 0,
    downloadUpdate: 0,
    quitAndInstall: [],
    setFeedURL: [],
  };
  const autoUpdater = Object.assign(emitter, {
    autoDownload: true,
    autoInstallOnAppQuit: true,
    autoRunAppAfterInstall: false,
    disableWebInstaller: false,
    allowPrerelease: true,
    allowDowngrade: true,
    logger: null,
    _feedOptions: null,
    _checkHandler: async () => ({ isUpdateAvailable: false, updateInfo: { version: "1.6.1" } }),
    _downloadHandler: async () => [],
    setFeedURL(opts) {
      this._feedOptions = opts;
      calls.setFeedURL.push(opts);
    },
    async checkForUpdates() {
      calls.checkForUpdates += 1;
      return this._checkHandler(this._feedOptions);
    },
    async downloadUpdate(token) {
      calls.downloadUpdate += 1;
      return this._downloadHandler(token, this._feedOptions);
    },
    quitAndInstall(isSilent, isForceRunAfter) {
      calls.quitAndInstall.push({ isSilent, isForceRunAfter });
    },
  });
  return { autoUpdater, CancellationToken: FakeCancellationToken, calls };
}

function loadMain({ version = "1.6.1", isPackaged = false, platform = "win32", arch = "x64", httpsGet = null, fakeUpdater = null, net = null, shell = null, env = {}, argv = [] } = {}) {
  const appDir = path.join(__dirname, "../app");
  const handlers = new Map();
  const appListeners = new Map();
  const exited = [];
  const trayState = { tooltip: "", menu: [] };
  const openedUrls = [];
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-upd-test-"));
  const electron = {
    app: {
      isPackaged,
      getVersion: () => version,
      getPath: kind => (kind === "temp" ? tempRoot : tempRoot),
      setPath() {},
      getLoginItemSettings: () => ({ wasOpenedAtLogin: false, openAtLogin: false }),
      setLoginItemSettings() {},
      requestSingleInstanceLock: () => false,
      on: (evt, fn) => appListeners.set(evt, fn),
      quit() {},
      exit: code => exited.push(code),
    },
    Menu: {
      buildFromTemplate: items => items,
    },
    Tray: class FakeTray {
      setToolTip(t) { trayState.tooltip = t; }
      setContextMenu(m) { trayState.menu = m; }
      on() {}
    },
    ipcMain: { handle: (name, handler) => handlers.set(name, handler) },
    nativeTheme: { shouldUseDarkColors: true, on() {} },
    shell: shell || {
      openExternal: url => {
        openedUrls.push(url);
        return Promise.resolve(true);
      },
    },
    net,
  };
  const httpsMod = httpsGet ? { ...require("node:https"), get: httpsGet } : require("node:https");
  const baseEnv = Object.prototype.hasOwnProperty.call(env, "NEOS75_HOME")
    ? { ...env }
    : { NEOS75_HOME: path.join(tempRoot, "home"), ...env };
  const context = vm.createContext({
    __dirname: appDir,
    URL,
    Buffer,
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    process: {
      platform,
      arch,
      pid: process.pid,
      resourcesPath: path.join(tempRoot, "resources"),
      execPath: platform === "win32" ? path.join(tempRoot, "app", "Neos75Screen.exe") : path.join(tempRoot, "Neos75Screen.app/Contents/MacOS/Neos75Screen"),
      argv: ["Neos75Screen.exe", ...argv],
      env: baseEnv,
      kill: process.kill.bind(process),
    },
    require: name => {
      if (name === "electron") return electron;
      if (name === "https") return httpsMod;
      if (name === "electron-updater" && fakeUpdater) return fakeUpdater;
      return require(name);
    },
  });
  vm.runInContext(fs.readFileSync(path.join(appDir, "main.js"), "utf8"), context);
  if (fakeUpdater) {
    context.__fakeUpdater = fakeUpdater;
    vm.runInContext("loadAutoUpdaterOverride = () => __fakeUpdater", context);
  }
  return { context, handlers, appListeners, exited, trayState, openedUrls, tempRoot };
}

test("packaged Windows uses electron-updater for checkForUpdates and sanitizes HTML release notes", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.7.0",
      tag: "v1.7.0",
      releaseDate: "2026-12-10T08:00:00.000Z",
      releaseNotes: "<h3>更新内容</h3><ul><li>接入 electron-updater 自动更新</li><li>顶栏新增显眼更新提醒 &amp; 开关</li></ul><script>alert(1)</script>",
      files: [{ url: "Neos75Screen-Setup-1.7.0.exe", size: 215000000, sha512: "abc" }],
    },
  });
  const { handlers, tempRoot } = loadMain({ version: "1.6.1", isPackaged: true, platform: "win32", fakeUpdater: fake });
  try {
    const res = await handlers.get("check-updates")(null, { force: true });
    assert.equal(fake.calls.checkForUpdates, 1);
    assert.equal(fake.autoUpdater.autoDownload, false);
    assert.equal(fake.autoUpdater.autoInstallOnAppQuit, false);
    assert.equal(fake.autoUpdater.disableWebInstaller, true);
    assert.equal(fake.autoUpdater.allowPrerelease, false);
    assert.equal(res.error, null);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.latest, "1.7.0");
    assert.equal(res.canAutoUpdate, true);
    assert.equal(res.autoUpdateKind, "electron-updater");
    assert.equal(res.engine, "electron-updater");
    assert.equal(res.assetName, "Neos75Screen-Setup-1.7.0.exe");
    assert.equal(res.assetSize, 215000000);
    assert.equal(res.releaseUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.7.0");
    assert.equal(res.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.0/Neos75Screen-Setup-1.7.0.exe");
    assert.match(res.notes, /- 接入 electron-updater 自动更新/);
    assert.match(res.notes, /& 开关/);
    assert.doesNotMatch(res.notes, /<script>/i);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("falls back cleanly to GitHub Releases API when latest.yml is missing from a release", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async () => {
    const err = new Error("Cannot find latest.yml in the latest release artifacts");
    err.code = "ERR_UPDATER_CHANNEL_FILE_NOT_FOUND";
    throw err;
  };
  const { context, handlers, tempRoot } = loadMain({ version: "1.6.0", isPackaged: true, platform: "win32", fakeUpdater: fake });
  try {
    context.release = {
      tag_name: "v1.6.1",
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.6.1",
      body: "- Fallback release note",
      assets: [{
        name: "Neos75Screen-Setup-1.6.1.exe",
        browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.6.1/Neos75Screen-Setup-1.6.1.exe",
        size: 216702163,
      }],
    };
    vm.runInContext("fetchJsonHttps = async () => [release]", context);

    const res = await handlers.get("check-updates")(null, { force: true });
    assert.equal(res.error, null);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.latest, "1.6.1");
    assert.equal(res.engine, "github-api");
    assert.equal(res.canAutoUpdate, false);
    assert.equal(res.assetName, "Neos75Screen-Setup-1.6.1.exe");
    assert.equal(res.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.6.1/Neos75Screen-Setup-1.6.1.exe");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("startInAppUpdate guards flashing.lock, supports CancellationToken cancel/retry, stops neos75d, and calls quitAndInstall(true, true)", async () => {
  let shutdownHits = 0;
  let shutdownToken = null;
  const srv = http.createServer((req, res) => {
    if (req.method === "GET" && req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, pid: process.pid }));
      return;
    }
    if (req.method === "POST" && req.url === "/api/shutdown") {
      shutdownHits += 1;
      shutdownToken = req.headers["x-neos75-token"];
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise(resolve => srv.listen(0, "127.0.0.1", resolve));
  const port = srv.address().port;

  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.7.0",
      tag: "v1.7.0",
      files: [{ url: "Neos75Screen-Setup-1.7.0.exe", size: 100000 }],
    },
  });

  let blockDownload = true;
  fake.autoUpdater._downloadHandler = token => new Promise((resolve, reject) => {
    fake.autoUpdater.emit("download-progress", { percent: 35, transferred: 35000, total: 100000, bytesPerSecond: 2048000 });
    if (blockDownload) {
      token.onCancel(() => {
        const err = new Error("Cancelled");
        err.name = "CancellationError";
        reject(err);
      });
      return;
    }
    setTimeout(() => {
      fake.autoUpdater.emit("download-progress", { percent: 99, transferred: 99000, total: 100000, bytesPerSecond: 4096000 });
      fake.autoUpdater.emit("update-downloaded", { version: "1.7.0" });
      resolve(["Neos75Screen-Setup-1.7.0.exe"]);
    }, 15);
  });

  const { context, handlers, tempRoot } = loadMain({
    version: "1.6.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
  });
  try {
    const home = path.join(tempRoot, "home");
    const previewsDir = path.join(home, "previews");
    fs.mkdirSync(previewsDir, { recursive: true });
    fs.writeFileSync(path.join(previewsDir, "stale.png"), "png", "utf8");
    fs.writeFileSync(
      path.join(home, "service.json"),
      JSON.stringify({ port, token: "tok-test-170", pid: process.pid }),
      "utf8",
    );

    const progressEvents = [];
    const mainFrame = {};
    vm.runInContext("win = __testWin", Object.assign(context, {
      __testWin: {
        isDestroyed: () => false,
        webContents: {
          mainFrame,
          send: (ch, data) => { if (ch === "update-progress") progressEvents.push(data); },
        },
      },
    }));

    // 1. Refuse update while flashing.lock holds an active PID
    const lockFile = path.join(home, "flashing.lock");
    fs.writeFileSync(lockFile, JSON.stringify({ pid: process.pid }), "utf8");
    const locked = await handlers.get("install-update")({ senderFrame: mainFrame });
    assert.equal(locked.ok, false);
    assert.match(locked.error, /正在刷写屏幕固件/);
    fs.rmSync(lockFile, { force: true });

    // 2. Start download, cancel mid-flight via IPC
    const pendingCancel = handlers.get("install-update")({ senderFrame: mainFrame });
    for (let i = 0; i < 30 && !progressEvents.some(e => e.state === "downloading" && e.transferred > 0); i++) {
      await new Promise(r => setTimeout(r, 15));
    }
    const cancelRes = handlers.get("cancel-update")({ senderFrame: mainFrame });
    assert.equal(cancelRes.ok, true);
    const cancelled = await pendingCancel;
    assert.equal(cancelled.ok, false);
    assert.equal(cancelled.cancelled, true);
    assert.equal(progressEvents.at(-1).state, "cancelled");
    assert.equal(fake.calls.quitAndInstall.length, 0);

    // 3. Immediate retry completes download, clears previews, stops neos75d, calls quitAndInstall(true, true)
    progressEvents.length = 0;
    blockDownload = false;
    const ok = await handlers.get("install-update")({ senderFrame: mainFrame });
    assert.equal(ok.ok, true);
    assert.equal(ok.installing, true);
    assert.equal(ok.version, "1.7.0");
    assert.equal(shutdownHits, 1, "neos75d must receive POST /api/shutdown before quitAndInstall");
    assert.equal(shutdownToken, "tok-test-170");
    assert.equal(fs.existsSync(path.join(previewsDir, "stale.png")), false, "cached previews should be cleared");
    assert.deepEqual(fake.calls.quitAndInstall, [{ isSilent: true, isForceRunAfter: true }]);
    assert.equal(vm.runInContext("installingUpdate", context), true);
    const states = progressEvents.map(e => e.state);
    assert.ok(states.includes("downloading"));
    assert.ok(states.includes("verifying"));
    assert.equal(states.at(-1), "installing");
  } finally {
    await new Promise(resolve => srv.close(resolve));
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("macOS ad-hoc build uses GitHub Releases detection without invoking Squirrel.Mac", async () => {
  const fake = createFakeAutoUpdater();
  const { context, handlers, tempRoot } = loadMain({ version: "1.6.1", isPackaged: true, platform: "darwin", arch: "arm64", fakeUpdater: fake });
  try {
    context.release = {
      tag_name: "v1.7.0",
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.7.0",
      body: "- macOS DMG release",
      assets: [{
        name: "Neos75Screen-1.7.0-arm64.dmg",
        browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.0/Neos75Screen-1.7.0-arm64.dmg",
        size: 207000000,
      }],
    };
    vm.runInContext("fetchJsonHttps = async () => [release]", context);

    const res = await handlers.get("check-updates")(null, { force: true });
    assert.equal(fake.calls.checkForUpdates, 0);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.canAutoUpdate, false);
    assert.equal(res.engine, "github-api");
    assert.equal(res.assetName, "Neos75Screen-1.7.0-arm64.dmg");
    assert.equal(res.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.0/Neos75Screen-1.7.0-arm64.dmg");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("interface style is persisted independently of the keyboard finish", () => {
  const { handlers, tempRoot } = loadMain({ version: "1.6.1", isPackaged: true });
  try {
    const get = handlers.get("app-settings");
    const set = changes => handlers.get("set-app-settings")(null, changes);
    assert.equal(get().uiStyle, "glass");
    assert.equal(set({ uiStyle: "renaissance" }).theme, "hades");
    assert.equal(set({ theme: "venus" }).uiStyle, "renaissance");
    assert.equal(set({ uiStyle: "unknown" }).uiStyle, "renaissance");
    const saved = JSON.parse(fs.readFileSync(path.join(tempRoot, "home", "app.json"), "utf8"));
    assert.equal(saved.uiStyle, "renaissance");
    assert.equal(set({ uiStyle: "glass" }).theme, "venus");
    assert.equal(get().uiStyle, "glass");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("autoCheckUpdates defaults to true and persists manual toggle in app.json", () => {
  const { handlers, tempRoot } = loadMain({ version: "1.6.1", isPackaged: true });
  try {
    const initial = handlers.get("app-settings")();
    assert.equal(initial.autoCheckUpdates, true);

    const off = handlers.get("set-app-settings")(null, { autoCheckUpdates: false });
    assert.equal(off.autoCheckUpdates, false);
    assert.equal(handlers.get("app-settings")().autoCheckUpdates, false);

    const saved = JSON.parse(fs.readFileSync(path.join(tempRoot, "home", "app.json"), "utf8"));
    assert.equal(saved.autoCheckUpdates, false);

    const on = handlers.get("set-app-settings")(null, { autoCheckUpdates: true });
    assert.equal(on.autoCheckUpdates, true);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("package config, renderer DOM IDs, and preload bridge match electron-updater contract", () => {
  const appDir = path.join(__dirname, "../app");
  const html = fs.readFileSync(path.join(appDir, "renderer/index.html"), "utf8");
  const preload = fs.readFileSync(path.join(appDir, "preload.js"), "utf8");
  const pkg = JSON.parse(fs.readFileSync(path.join(appDir, "package.json"), "utf8"));

  for (const id of [
    "tb-update",
    "tb-update-text",
    "nav-update-badge",
    "s-auto-check-updates",
    "s-update-channel",
    "s-update-source",
    "s-update",
    "s-version",
    "s-version-channel",
    "s-update-status",
    "s-check-update",
    "s-install-update",
    "s-cancel-update",
    "s-download-update",
    "s-release-notes",
    "s-update-progress",
    "s-update-bar",
    "s-update-fill",
    "s-update-text",
    "s-update-pct",
    "s-update-notes",
  ]) {
    assert.match(html, new RegExp(`id="${id}"`), `missing #${id} in renderer/index.html`);
  }

  for (const method of ["checkUpdates", "openUpdateLink", "installUpdate", "cancelUpdate", "onUpdateStatus", "onUpdateProgress", "onOpenUpdateView"]) {
    assert.match(preload, new RegExp(`\\b${method}\\s*:`), `missing window.neos.${method} in preload.js`);
  }
  assert.match(html, /id="s-update-status"[^>]*role="status"/);
  assert.match(html, /id="s-update-bar"[^>]*aria-label=/);
  assert.match(html, /data-channel="stable"/);
  assert.match(html, /data-channel="beta"/);
  assert.match(html, /data-source="auto"/);
  assert.match(html, /data-source="mirror"/);
  assert.match(html, /data-source="github"/);

  assert.ok(pkg.dependencies && pkg.dependencies["electron-updater"], "electron-updater must be in app/package.json dependencies");
  assert.equal(pkg.build?.win?.verifyUpdateCodeSignature, false, "unsigned Windows NSIS must set win.verifyUpdateCodeSignature=false");
  assert.ok(Array.isArray(pkg.build?.publish) && pkg.build.publish[0]?.provider === "github", "build.publish must declare GitHub provider");
  assert.ok(Array.isArray(pkg.build?.files) && pkg.build.files.includes("main/**/*"), "build.files must include main/**/*");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).createUpdater, "function");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).formatUpdaterError, "function");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).isPrereleaseVersion, "function");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).resolveUpdateChannel, "function");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).resolveUpdateSource, "function");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).isFallbackEligibleError, "function");
  assert.equal(typeof require(path.join(appDir, "main", "updater")).DEFAULT_MIRROR_HOST, "string");
  assert.equal(typeof require(path.join(appDir, "main", "flasher")).createFlasher, "function");
  const eu = require(path.join(appDir, "node_modules", "electron-updater"));
  assert.equal(typeof eu.NsisUpdater, "function");
  assert.equal(typeof eu.CancellationToken, "function");
});

test("formatUpdaterError maps technical/network failures to clean single-line Chinese messages", () => {
  const { formatUpdaterError } = require(path.join(__dirname, "../app/main/updater"));
  assert.match(formatUpdaterError(new Error("net::ERR_CONNECTION_TIMED_OUT\n    at ClientRequest.<anonymous> (x.js:1:1)")), /超时/);
  assert.match(formatUpdaterError(new Error("net::ERR_NAME_NOT_RESOLVED")), /无法连接 GitHub/);
  assert.match(formatUpdaterError(Object.assign(new Error("sha512 checksum mismatch"), { code: "ERR_CHECKSUM_MISMATCH" })), /SHA-512 校验失败/);
  assert.match(formatUpdaterError(Object.assign(new Error("not signed by the application owner"), { code: "ERR_UPDATER_INVALID_SIGNATURE" })), /签名校验未通过/);
  assert.match(formatUpdaterError(Object.assign(new Error("ENOSPC: no space left on device"), { code: "ENOSPC" })), /磁盘空间不足/);
  assert.match(formatUpdaterError(new Error("HTTP 403")), /403/);
  const stripped = formatUpdaterError(new Error("Custom boom\n    at foo (a.js:10:2)\n    at bar (b.js:20:3)"));
  assert.equal(stripped, "Custom boom");
  assert.doesNotMatch(stripped, /\n/);
});

test("background check failure preserves cached update badge and tray menu, and missing app-update.yml falls back to GitHub API", async () => {
  const fake = createFakeAutoUpdater();
  let mode = "ok";
  fake.autoUpdater._checkHandler = async () => {
    if (mode === "ok") {
      return {
        isUpdateAvailable: true,
        updateInfo: {
          version: "1.8.0",
          tag: "v1.8.0",
          files: [{ url: "Neos75Screen-Setup-1.8.0.exe", size: 200000 }],
        },
      };
    }
    if (mode === "offline") {
      throw new Error("net::ERR_INTERNET_DISCONNECTED\n    at net.js:1:1");
    }
    const enoent = new Error("ENOENT: no such file or directory, open 'app-update.yml'");
    enoent.code = "ENOENT";
    throw enoent;
  };
  const { context, handlers, trayState, tempRoot } = loadMain({
    version: "1.6.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
    argv: ["--updated"],
  });
  try {
    const statusEvents = [];
    vm.runInContext("tray = new Tray(); win = __testWin", Object.assign(context, {
      __testWin: {
        isDestroyed: () => false,
        webContents: { mainFrame: {}, send: (ch, data) => { if (ch === "update-status") statusEvents.push(data); } },
      },
    }));

    // --updated flag surfaces justUpdated once
    const firstInfo = await handlers.get("info")();
    const secondInfo = await handlers.get("info")();
    assert.equal(firstInfo.justUpdated, true);
    assert.equal(secondInfo.justUpdated, false);

    // Initial check succeeds -> tray shows new version
    const found = await handlers.get("check-updates")(null, { force: true });
    assert.equal(found.hasUpdate, true);
    assert.equal(found.latest, "1.8.0");
    assert.ok(trayState.menu.some(item => item.label && item.label.includes("发现新版本 v1.8.0")));
    assert.match(trayState.tooltip, /v1\.8\.0/);

    // Subsequent background check fails offline -> cached update preserved, no error blasted to UI
    const beforeCount = statusEvents.length;
    mode = "offline";
    const bgRes = await vm.runInContext("checkForUpdates({ force: true, background: true })", context);
    assert.equal(bgRes.hasUpdate, true);
    assert.equal(bgRes.latest, "1.8.0");
    assert.equal(statusEvents.length, beforeCount, "background error must not overwrite UI badge");

    // Manual check with missing app-update.yml falls back cleanly to GitHub Releases API
    mode = "enoent";
    context.release = {
      tag_name: "v1.8.1",
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.1",
      body: "* Fallback without app-update.yml",
      assets: [{
        name: "Neos75Screen-Setup-1.8.1.exe",
        browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.1/Neos75Screen-Setup-1.8.1.exe",
        size: 205000000,
      }],
    };
    vm.runInContext("fetchJsonHttps = async () => [release]", context);
    const fb = await handlers.get("check-updates")(null, { force: true });
    assert.equal(fb.error, null);
    assert.equal(fb.engine, "github-api");
    assert.equal(fb.latest, "1.8.1");
    assert.equal(fb.canAutoUpdate, false);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("quitAndInstall failure recovers state & restarts service, clears LOCALAPPDATA previews, and blocks firmware-start while updating", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.9.0",
      tag: "v1.9.0",
      files: [{ url: "Neos75Screen-Setup-1.9.0.exe", size: 50000 }],
    },
  });
  let releaseDownload;
  fake.autoUpdater._downloadHandler = () => new Promise(resolve => {
    releaseDownload = () => {
      fake.autoUpdater.emit("update-downloaded", { version: "1.9.0" });
      resolve(["Neos75Screen-Setup-1.9.0.exe"]);
    };
  });
  // Simulate NsisUpdater emitting an error inside quitAndInstall (e.g. AV EACCES / missing file)
  fake.autoUpdater.quitAndInstall = () => {
    const err = Object.assign(new Error("EACCES: permission denied"), { code: "EACCES" });
    fake.autoUpdater.emit("error", err);
  };

  const tempLocal = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-local-cache-"));
  const { context, handlers, tempRoot } = loadMain({
    version: "1.6.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
    env: {
      NEOS75_HOME: "",
      APPDATA: path.join(tempLocal, "roaming"),
      LOCALAPPDATA: path.join(tempLocal, "local"),
    },
  });
  try {
    const localPreviews = path.join(tempLocal, "local", "neos75screen", "previews");
    fs.mkdirSync(localPreviews, { recursive: true });
    fs.writeFileSync(path.join(localPreviews, "old_thumb.png"), "png", "utf8");

    const mainFrame = {};
    const progressEvents = [];
    let recoverHits = 0;
    vm.runInContext("win = __testWin; ensureService = async () => { __recoverHits(); return { port: 1, token: 't', pid: 1, spawned: true }; }", Object.assign(context, {
      __recoverHits: () => { recoverHits += 1; },
      __testWin: {
        isDestroyed: () => false,
        webContents: { mainFrame, send: (ch, data) => { if (ch === "update-progress") progressEvents.push(data); } },
      },
    }));

    const pending = handlers.get("install-update")({ senderFrame: mainFrame });
    for (let i = 0; i < 30 && !releaseDownload; i++) await new Promise(r => setTimeout(r, 10));

    // Mutual exclusion: firmware-start must be refused while update download is active
    const fwBlocked = await handlers.get("firmware-start")({ senderFrame: mainFrame }, { action: "patch" });
    assert.equal(fwBlocked.ok, false);
    assert.match(fwBlocked.error, /正在下载或安装应用更新/);

    // Complete download -> quitAndInstall fails -> state resets, LOCALAPPDATA previews cleared, service recovers
    releaseDownload();
    const res = await pending;
    assert.equal(res.ok, false);
    assert.match(res.error, /启动安装程序失败/);
    assert.equal(vm.runInContext("installingUpdate", context), false);
    assert.equal(vm.runInContext("quitting", context), false);
    assert.equal(progressEvents.at(-1).active, false);
    assert.equal(progressEvents.at(-1).state, "error");
    assert.equal(recoverHits, 1, "service must recover if quitAndInstall fails after stopping neos75d");
    assert.equal(fs.existsSync(path.join(localPreviews, "old_thumb.png")), false, "LOCALAPPDATA preview cache must be cleared");
  } finally {
    fs.rmSync(tempLocal, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("quitAndInstall synchronous throw after stopping service also recovers neos75d once", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.9.1",
      tag: "v1.9.1",
      files: [{ url: "Neos75Screen-Setup-1.9.1.exe", size: 50000 }],
    },
  });
  fake.autoUpdater._downloadHandler = async () => {
    fake.autoUpdater.emit("update-downloaded", { version: "1.9.1" });
    return ["Neos75Screen-Setup-1.9.1.exe"];
  };
  fake.autoUpdater.quitAndInstall = () => {
    throw new Error("spawn EACCES");
  };

  const { context, handlers, tempRoot } = loadMain({
    version: "1.6.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
  });
  try {
    const mainFrame = {};
    let recoverHits = 0;
    vm.runInContext("win = __testWin; ensureService = async () => { __recoverHits(); return { port: 2, token: 't2', pid: 2, spawned: true }; }", Object.assign(context, {
      __recoverHits: () => { recoverHits += 1; },
      __testWin: { isDestroyed: () => false, webContents: { mainFrame, send() {} } },
    }));

    const res = await handlers.get("install-update")({ senderFrame: mainFrame });
    assert.equal(res.ok, false);
    assert.equal(vm.runInContext("installingUpdate", context), false);
    assert.equal(vm.runInContext("quitting", context), false);
    assert.equal(recoverHits, 1, "synchronous throw in quitAndInstall must still recover the stopped service once");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("cleanupPendingUpdateCache removes redundant installed pending installer while preserving delta baseline and newer pending downloads", async () => {
  const tempLocal = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-pending-clean-"));
  const { context, tempRoot } = loadMain({
    version: "1.7.4",
    isPackaged: true,
    platform: "win32",
    env: { LOCALAPPDATA: tempLocal },
  });
  try {
    const resourcesDir = path.join(tempRoot, "resources");
    fs.mkdirSync(resourcesDir, { recursive: true });
    fs.writeFileSync(path.join(resourcesDir, "app-update.yml"), "provider: github\nupdaterCacheDirName: custom-neos75-updater\n", "utf8");

    const cacheDir = path.join(tempLocal, "custom-neos75-updater");
    const pendingDir = path.join(cacheDir, "pending");
    const baselineExe = path.join(cacheDir, "installer.exe");
    const baselineMap = path.join(cacheDir, "current.blockmap");
    fs.mkdirSync(pendingDir, { recursive: true });
    fs.writeFileSync(baselineExe, "baseline", "utf8");
    fs.writeFileSync(baselineMap, "map", "utf8");

    // 1) Newer pre-downloaded installer (> 1.7.4) on normal boot must be preserved
    fs.writeFileSync(path.join(pendingDir, "Neos75Screen-Setup-1.8.0.exe"), "new", "utf8");
    fs.writeFileSync(path.join(pendingDir, "update-info.json"), JSON.stringify({ fileName: "Neos75Screen-Setup-1.8.0.exe" }), "utf8");
    const kept = await vm.runInContext("cleanupPendingUpdateCache({ justUpdated: false })", context);
    assert.equal(kept, false);
    assert.equal(fs.existsSync(pendingDir), true, "newer pending update must not be deleted");

    // 2) Already-installed version (<= 1.7.4) on normal boot is cleaned while delta baseline stays
    fs.writeFileSync(path.join(pendingDir, "update-info.json"), JSON.stringify({ fileName: "Neos75Screen-Setup-1.7.4.exe" }), "utf8");
    const cleanedOld = await vm.runInContext("cleanupPendingUpdateCache({ justUpdated: false })", context);
    assert.equal(cleanedOld, true);
    assert.equal(fs.existsSync(pendingDir), false, "installed pending dir must be removed");
    assert.equal(fs.existsSync(baselineExe), true, "parent installer.exe baseline must be preserved");
    assert.equal(fs.existsSync(baselineMap), true, "parent current.blockmap baseline must be preserved");

    // 3) --updated launch cleans pending dir unconditionally (even without reading update-info.json)
    fs.mkdirSync(pendingDir, { recursive: true });
    fs.writeFileSync(path.join(pendingDir, "Neos75Screen-Setup-1.7.4.exe"), "dup", "utf8");
    const cleanedAfterUpdate = await vm.runInContext("cleanupPendingUpdateCache({ justUpdated: true })", context);
    assert.equal(cleanedAfterUpdate, true);
    assert.equal(fs.existsSync(pendingDir), false);
    assert.equal(fs.existsSync(baselineExe), true);
  } finally {
    fs.rmSync(tempLocal, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("updateChannel auto-infers from build version without freezing on unrelated settings, and persists explicit user choice", () => {
  // 1) Stable build defaults to stable (auto)
  const stableApp = loadMain({ version: "1.7.5", isPackaged: true });
  try {
    const s0 = stableApp.handlers.get("app-settings")();
    assert.equal(s0.updateChannel, "stable");
    assert.equal(s0.updateChannelAuto, true);

    // Changing unrelated setting does not persist updateChannel
    stableApp.handlers.get("set-app-settings")(null, { theme: "selene" });
    const raw1 = JSON.parse(fs.readFileSync(path.join(stableApp.tempRoot, "home", "app.json"), "utf8"));
    assert.equal(Object.prototype.hasOwnProperty.call(raw1, "updateChannel"), false);

    // Explicit opt-in to beta persists in app.json
    const sBeta = stableApp.handlers.get("set-app-settings")(null, { updateChannel: "beta" });
    assert.equal(sBeta.updateChannel, "beta");
    assert.equal(sBeta.updateChannelAuto, false);
    const raw2 = JSON.parse(fs.readFileSync(path.join(stableApp.tempRoot, "home", "app.json"), "utf8"));
    assert.equal(raw2.updateChannel, "beta");
  } finally {
    fs.rmSync(stableApp.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // 2) Prerelease build auto-infers beta when unset, and returns to stable once upgraded to 1.8.0
  const sharedHome = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-ch-auto-"));
  const betaApp = loadMain({ version: "1.8.0-beta.1", isPackaged: true, env: { NEOS75_HOME: sharedHome } });
  try {
    const s0 = betaApp.handlers.get("app-settings")();
    assert.equal(s0.updateChannel, "beta");
    assert.equal(s0.updateChannelAuto, true);

    // Unrelated setting save must NOT freeze updateChannel="beta"
    betaApp.handlers.get("set-app-settings")(null, { closeToTray: false });
    const raw = JSON.parse(fs.readFileSync(path.join(sharedHome, "app.json"), "utf8"));
    assert.equal(Object.prototype.hasOwnProperty.call(raw, "updateChannel"), false);
  } finally {
    fs.rmSync(betaApp.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  const promotedApp = loadMain({ version: "1.8.0", isPackaged: true, env: { NEOS75_HOME: sharedHome } });
  try {
    const sPromoted = promotedApp.handlers.get("app-settings")();
    assert.equal(sPromoted.updateChannel, "stable");
    assert.equal(sPromoted.updateChannelAuto, true);
    assert.equal(sPromoted.closeToTray, false);
  } finally {
    fs.rmSync(promotedApp.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    fs.rmSync(sharedHome, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Windows electron-updater switches between stable and beta channels, labels prereleases, and blocks auto-downgrade when switching back to stable", async () => {
  const fake = createFakeAutoUpdater();
  const seenConfigs = [];
  fake.autoUpdater._checkHandler = async () => {
    seenConfigs.push({
      allowPrerelease: fake.autoUpdater.allowPrerelease,
      allowDowngrade: fake.autoUpdater.allowDowngrade,
      channel: fake.autoUpdater.channel,
    });
    if (fake.autoUpdater.allowPrerelease) {
      return {
        isUpdateAvailable: true,
        updateInfo: {
          version: "1.8.0-beta.1",
          tag: "v1.8.0-beta.1",
          releaseDate: "2026-12-11T08:00:00.000Z",
          releaseNotes: "- 测试版预览功能",
          files: [{ url: "Neos75Screen-Setup-1.8.0-beta.1.exe", size: 150000000 }],
        },
      };
    }
    return {
      isUpdateAvailable: false,
      updateInfo: {
        version: "1.7.5",
        tag: "v1.7.5",
        files: [{ url: "Neos75Screen-Setup-1.7.5.exe", size: 147000000 }],
      },
    };
  };

  // Start on stable 1.7.5 -> switch to beta -> sees 1.8.0-beta.1 -> switch back to stable -> cache cleared
  const { context, handlers, trayState, tempRoot } = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
  });
  try {
    context.__betaReleases = [
      {
        tag_name: "v1.8.0-beta.1",
        draft: false,
        prerelease: true,
        published_at: "2026-12-11T08:00:00Z",
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0-beta.1",
        body: "- 测试版预览功能",
        assets: [
          {
            name: "Neos75Screen-Setup-1.8.0-beta.1.exe",
            browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1/Neos75Screen-Setup-1.8.0-beta.1.exe",
            size: 150000000,
          },
          { name: "latest.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1/latest.yml", size: 420 },
          { name: "beta.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1/beta.yml", size: 420 },
        ],
      },
      {
        tag_name: "v1.7.5",
        draft: false,
        prerelease: false,
        published_at: "2026-12-09T16:07:30Z",
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.7.5",
        assets: [
          { name: "Neos75Screen-Setup-1.7.5.exe", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.5/Neos75Screen-Setup-1.7.5.exe", size: 147000000 },
          { name: "latest.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.5/latest.yml", size: 410 },
        ],
      },
    ];
    vm.runInContext("tray = new Tray(); fetchJsonHttps = async () => __betaReleases;", context);

    const stableRes = await handlers.get("check-updates")(null, { force: true });
    assert.equal(stableRes.channel, "stable");
    assert.equal(stableRes.hasUpdate, false);
    assert.equal(seenConfigs[0].allowPrerelease, false);
    assert.equal(seenConfigs[0].allowDowngrade, false);
    assert.equal(seenConfigs[0].channel, undefined);
    assert.equal(fake.calls.setFeedURL.length, 0, "default stable check keeps app-update.yml feed untouched");

    handlers.get("set-app-settings")(null, { updateChannel: "beta" });
    const betaRes = await handlers.get("check-updates")(null, { force: false }); // cache was invalidated on switch!
    assert.equal(betaRes.channel, "beta");
    assert.equal(betaRes.hasUpdate, true);
    assert.equal(betaRes.isPrerelease, true);
    assert.equal(betaRes.latest, "1.8.0-beta.1");
    assert.equal(betaRes.canAutoUpdate, true);
    assert.equal(seenConfigs[1].allowPrerelease, true);
    assert.equal(seenConfigs[1].allowDowngrade, false);
    assert.equal(seenConfigs[1].channel, undefined);
    assert.deepEqual(fake.calls.setFeedURL.at(-1), {
      provider: "generic",
      url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1",
      useMultipleRangeRequest: false,
    });
    assert.ok(trayState.menu.some(item => item.label && item.label.includes("发现测试版 v1.8.0-beta.1")));

    // Switching back to stable clears stale beta tray notice immediately and restores GitHubProvider feed
    handlers.get("set-app-settings")(null, { updateChannel: "stable" });
    assert.equal(trayState.menu.some(item => item.label && item.label.includes("v1.8.0-beta.1")), false);
    const stableAgain = await handlers.get("check-updates")(null, { force: true });
    assert.equal(stableAgain.channel, "stable");
    assert.equal(stableAgain.hasUpdate, false);
    assert.deepEqual(fake.calls.setFeedURL.at(-1), {
      provider: "github",
      owner: "Tsukumi233",
      repo: "aula-neos75-screen",
      releaseType: "release",
    });
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // On 1.8.0-beta.1 switched to stable channel while latest stable is 1.7.5 -> aheadOfStable=true, no auto-downgrade
  const fakeBeta = createFakeAutoUpdater();
  fakeBeta.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: false,
    updateInfo: {
      version: "1.7.5",
      tag: "v1.7.5",
      files: [{ url: "Neos75Screen-Setup-1.7.5.exe", size: 147000000 }],
    },
  });
  const betaBuild = loadMain({
    version: "1.8.0-beta.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fakeBeta,
  });
  try {
    const mainFrame = {};
    vm.runInContext("win = __testWin", Object.assign(betaBuild.context, {
      __testWin: { isDestroyed: () => false, webContents: { mainFrame, send() {} } },
    }));
    betaBuild.handlers.get("set-app-settings")(null, { updateChannel: "stable" });
    const res = await betaBuild.handlers.get("check-updates")(null, { force: true });
    assert.equal(res.channel, "stable");
    assert.equal(res.current, "1.8.0-beta.1");
    assert.equal(res.currentIsPrerelease, true);
    assert.equal(res.latest, "1.7.5");
    assert.equal(res.hasUpdate, false);
    assert.equal(res.canAutoUpdate, false);
    assert.equal(res.aheadOfStable, true);
    assert.equal(res.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.5/Neos75Screen-Setup-1.7.5.exe");

    // In-app update refuses automatic downgrade
    const inst = await betaBuild.handlers.get("install-update")({ senderFrame: mainFrame });
    assert.equal(inst.ok, false);
    assert.match(inst.error, /测试版.*正式版/);
  } finally {
    fs.rmSync(betaBuild.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("GitHub API beta channel picks highest SemVer across prereleases & stable, skips drafts, and graduates beta -> stable", async () => {
  const { context, handlers, tempRoot } = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "darwin",
    arch: "arm64",
  });
  try {
    const fetchedUrls = [];
    context.__releasesList = [
      {
        tag_name: "v1.9.0-beta.1",
        draft: true,
        prerelease: true,
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.9.0-beta.1",
        assets: [],
      },
      {
        tag_name: "v1.7.6",
        draft: false,
        prerelease: false,
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.7.6",
        body: "- Hotfix",
        assets: [{
          name: "Neos75Screen-1.7.6-arm64.dmg",
          browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.6/Neos75Screen-1.7.6-arm64.dmg",
          size: 200000000,
        }],
      },
      {
        tag_name: "v1.8.0-beta.2",
        draft: false,
        prerelease: true,
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0-beta.2",
        body: "- 修复预发布问题",
        assets: [{
          name: "Neos75Screen-1.8.0-beta.2-arm64.dmg",
          browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.2/Neos75Screen-1.8.0-beta.2-arm64.dmg",
          size: 205000000,
        }],
      },
    ];
    context.__latestStable = context.__releasesList[1];
    context.__fetchedUrls = fetchedUrls;
    vm.runInContext(`
      fetchJsonHttps = async url => {
        __fetchedUrls.push(url);
        return url.includes("/releases/latest") ? __latestStable : __releasesList;
      };
    `, context);

    // 1) Beta channel selects 1.8.0-beta.2 over newer-dated hotfix 1.7.6 and ignores draft 1.9.0-beta.1
    handlers.get("set-app-settings")(null, { updateChannel: "beta" });
    const betaRes = await handlers.get("check-updates")(null, { force: true });
    assert.match(fetchedUrls[0], /\/releases\?per_page=20$/);
    assert.equal(betaRes.hasUpdate, true);
    assert.equal(betaRes.latest, "1.8.0-beta.2");
    assert.equal(betaRes.isPrerelease, true);
    assert.equal(betaRes.assetName, "Neos75Screen-1.8.0-beta.2-arm64.dmg");

    // 2) Once 1.8.0 stable ships, beta channel automatically graduates to 1.8.0
    context.__releasesList.unshift({
      tag_name: "v1.8.0",
      draft: false,
      prerelease: false,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0",
      body: "- 正式版发布",
      assets: [{
        name: "Neos75Screen-1.8.0-arm64.dmg",
        browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-arm64.dmg",
        size: 206000000,
      }],
    });
    const gradRes = await handlers.get("check-updates")(null, { force: true });
    assert.equal(gradRes.hasUpdate, true);
    assert.equal(gradRes.latest, "1.8.0");
    assert.equal(gradRes.isPrerelease, false);

    // 3) Stable channel reads platform-filtered releases list and skips prereleases
    handlers.get("set-app-settings")(null, { updateChannel: "stable" });
    const stableRes = await handlers.get("check-updates")(null, { force: true });
    assert.match(fetchedUrls.at(-1), /\/releases\?per_page=20$/);
    assert.equal(stableRes.latest, "1.8.0");
    assert.equal(stableRes.isPrerelease, false);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Windows electron-updater missing manifest falls back cleanly to GitHub Releases list API (both pre-flight and 404)", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async () => {
    const err = Object.assign(new Error("Cannot find beta.yml in the latest release artifacts"), {
      code: "ERR_UPDATER_CHANNEL_FILE_NOT_FOUND",
    });
    throw err;
  };
  const { context, handlers, tempRoot } = loadMain({
    version: "1.8.0-beta.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
  });
  try {
    let apiCalls = 0;
    context.__countApi = () => { apiCalls += 1; };
    context.__list = [{
      tag_name: "v1.8.0-beta.2",
      draft: false,
      prerelease: true,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0-beta.2",
      body: "- Beta fallback note",
      assets: [{
        name: "Neos75Screen-Setup-1.8.0-beta.2.exe",
        browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.2/Neos75Screen-Setup-1.8.0-beta.2.exe",
        size: 148000000,
      }],
    }];
    vm.runInContext("fetchJsonHttps = async () => { __countApi(); return __list; }", context);

    // 1) Pre-flight: release assets lack latest.yml / beta.yml -> immediate API fallback without 404 roundtrip
    const res = await handlers.get("check-updates")(null, { force: true });
    assert.equal(res.error, null);
    assert.equal(res.channel, "beta");
    assert.equal(res.engine, "github-api");
    assert.equal(res.hasUpdate, true);
    assert.equal(res.latest, "1.8.0-beta.2");
    assert.equal(res.isPrerelease, true);
    assert.equal(res.canAutoUpdate, false);
    assert.equal(apiCalls, 1);
    assert.equal(fake.calls.checkForUpdates, 0);

    // 2) Release advertises only beta.yml -> GenericProvider uses channel:"beta" and falls back cleanly on 404 without re-fetching API
    context.__list[0].assets.push({
      name: "beta.yml",
      browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.2/beta.yml",
      size: 400,
    });
    const res2 = await handlers.get("check-updates")(null, { force: true });
    assert.equal(res2.error, null);
    assert.equal(res2.engine, "github-api");
    assert.equal(res2.hasUpdate, true);
    assert.equal(res2.latest, "1.8.0-beta.2");
    assert.equal(res2.canAutoUpdate, false);
    assert.equal(apiCalls, 2, "must reuse already-fetched release on manifest 404 fallback");
    assert.equal(fake.calls.checkForUpdates, 1);
    assert.equal(fake.calls.setFeedURL.at(-1).channel, "beta");
    assert.equal(fake.autoUpdater.allowDowngrade, false, "channel in setFeedURL must not flip allowDowngrade");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("switching updateChannel discards stale in-flight check results and is locked during active download", async () => {
  const fake = createFakeAutoUpdater();
  let resolveSlowBeta;
  fake.autoUpdater._checkHandler = () => {
    if (fake.autoUpdater.allowPrerelease) {
      return new Promise(resolve => {
        resolveSlowBeta = () => resolve({
          isUpdateAvailable: true,
          updateInfo: {
            version: "1.8.0-beta.1",
            tag: "v1.8.0-beta.1",
            files: [{ url: "Neos75Screen-Setup-1.8.0-beta.1.exe", size: 150000000 }],
          },
        });
      });
    }
    return Promise.resolve({
      isUpdateAvailable: false,
      updateInfo: {
        version: "1.7.5",
        tag: "v1.7.5",
        files: [{ url: "Neos75Screen-Setup-1.7.5.exe", size: 147000000 }],
      },
    });
  };
  let releaseDl;
  fake.autoUpdater._downloadHandler = token => new Promise((resolve, reject) => {
    fake.autoUpdater.emit("download-progress", { percent: 20, transferred: 20000, total: 100000, bytesPerSecond: 1000000 });
    token.onCancel(() => reject(Object.assign(new Error("Cancelled"), { name: "CancellationError" })));
    releaseDl = () => resolve(["Neos75Screen-Setup-1.8.0-beta.1.exe"]);
  });

  const { context, handlers, tempRoot } = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
  });
  try {
    const mainFrame = {};
    const statusEvents = [];
    context.__betaReleases = [{
      tag_name: "v1.8.0-beta.1",
      draft: false,
      prerelease: true,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0-beta.1",
      assets: [
        { name: "Neos75Screen-Setup-1.8.0-beta.1.exe", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1/Neos75Screen-Setup-1.8.0-beta.1.exe", size: 150000000 },
        { name: "latest.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1/latest.yml", size: 420 },
      ],
    }];
    vm.runInContext("win = __testWin; fetchJsonHttps = async () => __betaReleases;", Object.assign(context, {
      __testWin: {
        isDestroyed: () => false,
        webContents: { mainFrame, send: (ch, data) => { if (ch === "update-status") statusEvents.push(data); } },
      },
    }));

    // 1) Start slow beta check, immediately switch back to stable & finish fast stable check
    handlers.get("set-app-settings")(null, { updateChannel: "beta" });
    const slowBetaPromise = handlers.get("check-updates")(null, { force: true });
    for (let i = 0; i < 20 && !resolveSlowBeta; i++) await new Promise(r => setTimeout(r, 10));
    handlers.get("set-app-settings")(null, { updateChannel: "stable" });
    const fastStable = await handlers.get("check-updates")(null, { force: true });
    assert.equal(fastStable.channel, "stable");

    // When the stale beta check resolves later, it must NOT overwrite stable updateCache or emit update-status
    const beforeStatuses = statusEvents.length;
    resolveSlowBeta();
    await slowBetaPromise;
    assert.equal(statusEvents.length, beforeStatuses);
    assert.equal(vm.runInContext("getUpdateCache().channel", context), "stable");

    // 2) While beta download is active, set-app-settings refuses to change updateChannel
    resolveSlowBeta = null;
    fake.autoUpdater._checkHandler = async () => ({
      isUpdateAvailable: true,
      updateInfo: {
        version: "1.8.0-beta.1",
        tag: "v1.8.0-beta.1",
        files: [{ url: "Neos75Screen-Setup-1.8.0-beta.1.exe", size: 100000 }],
      },
    });
    handlers.get("set-app-settings")(null, { updateChannel: "beta" });
    const dlPromise = handlers.get("install-update")({ senderFrame: mainFrame });
    for (let i = 0; i < 30 && !releaseDl; i++) await new Promise(r => setTimeout(r, 10));
    const attempted = handlers.get("set-app-settings")(null, { updateChannel: "stable" });
    assert.equal(attempted.updateChannel, "beta", "channel must not mutate while download is active");
    const attemptedSrc = handlers.get("set-app-settings")(null, { updateSource: "mirror" });
    assert.equal(attemptedSrc.updateSource, "auto", "updateSource must not mutate while download is active");
    handlers.get("cancel-update")({ senderFrame: mainFrame });
    await dlPromise;
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("updateSource defaults to auto, persists in app.json, and switches feed cleanly between GitHub and mirror", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async feed => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.8.0",
      tag: "v1.8.0",
      files: [{ url: "Neos75Screen-Setup-1.8.0.exe", size: 150000000 }],
    },
  });
  const { handlers, tempRoot } = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
    env: { NEOS75_UPDATE_MIRROR_HOST: "keyboard.test.invalid" },
  });
  try {
    const s0 = handlers.get("app-settings")();
    assert.equal(s0.updateSource, "auto");

    // Explicit mirror mode sets feed host to mirror immediately
    const sMirror = handlers.get("set-app-settings")(null, { updateSource: "mirror" });
    assert.equal(sMirror.updateSource, "mirror");
    const saved = JSON.parse(fs.readFileSync(path.join(tempRoot, "home", "app.json"), "utf8"));
    assert.equal(saved.updateSource, "mirror");

    const mirrorRes = await handlers.get("check-updates")(null, { force: true });
    assert.equal(mirrorRes.source, "mirror");
    assert.equal(mirrorRes.resolvedSource, "mirror");
    assert.equal(fake.calls.setFeedURL.at(-1).host, "keyboard.test.invalid");
    assert.equal(mirrorRes.releaseUrl, "https://keyboard.test.invalid/?tag=v1.8.0");
    assert.equal(mirrorRes.downloadUrl, "https://keyboard.test.invalid/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe");

    // Switching back to github resets setFeedURL without host
    handlers.get("set-app-settings")(null, { updateSource: "github" });
    const ghRes = await handlers.get("check-updates")(null, { force: false }); // cache invalidated on switch
    assert.equal(ghRes.source, "github");
    assert.equal(ghRes.resolvedSource, "github");
    assert.equal(fake.calls.setFeedURL.at(-1).host, undefined);
    assert.equal(ghRes.releaseUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0");
    assert.equal(ghRes.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Windows auto mode falls back to mirror on GitHub check failure, pre-probe timeout, and download reset; github mode never falls back", async () => {
  // 1) Check-stage fallback: GitHub throws ERR_CONNECTION_TIMED_OUT -> mirror succeeds
  const fakeCheck = createFakeAutoUpdater();
  fakeCheck.autoUpdater._checkHandler = async feed => {
    if (!feed || !feed.host) {
      throw new Error("net::ERR_CONNECTION_TIMED_OUT");
    }
    return {
      isUpdateAvailable: true,
      updateInfo: {
        version: "1.8.0",
        tag: "v1.8.0",
        files: [{ url: "Neos75Screen-Setup-1.8.0.exe", size: 150000000 }],
      },
    };
  };
  const win1 = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fakeCheck,
    env: { NEOS75_UPDATE_MIRROR_HOST: "keyboard.test.invalid" },
  });
  try {
    const res = await win1.handlers.get("check-updates")(null, { force: true });
    assert.equal(res.error, null);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.source, "auto");
    assert.equal(res.resolvedSource, "mirror");
    assert.equal(fakeCheck.calls.checkForUpdates, 2);
    assert.equal(fakeCheck.calls.setFeedURL.at(-1).host, "keyboard.test.invalid");
    assert.equal(res.downloadUrl, "https://keyboard.test.invalid/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe");

    // In explicit github mode, timeout does NOT fall back to mirror
    win1.handlers.get("set-app-settings")(null, { updateSource: "github" });
    const beforeCalls = fakeCheck.calls.checkForUpdates;
    const ghOnly = await win1.handlers.get("check-updates")(null, { force: true });
    assert.equal(fakeCheck.calls.checkForUpdates, beforeCalls + 1);
    assert.match(ghOnly.error, /连接 GitHub 超时/);
    assert.equal(ghOnly.releaseUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases");
  } finally {
    fs.rmSync(win1.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // 2) Fast net.fetch pre-probe failure skips hanging au.checkForUpdates() on GitHub completely
  const fakeProbe = createFakeAutoUpdater();
  const seenFeeds = [];
  fakeProbe.autoUpdater._checkHandler = async feed => {
    seenFeeds.push(feed ? feed.host : null);
    return {
      isUpdateAvailable: true,
      updateInfo: {
        version: "1.8.0",
        tag: "v1.8.0",
        files: [{ url: "Neos75Screen-Setup-1.8.0.exe", size: 150000000 }],
      },
    };
  };
  const probedUrls = [];
  const winProbe = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fakeProbe,
    env: { NEOS75_UPDATE_MIRROR_HOST: "keyboard.test.invalid" },
    net: {
      fetch: async url => {
        probedUrls.push(url);
        throw Object.assign(new Error("net::ERR_CONNECTION_TIMED_OUT"), { code: "ERR_CONNECTION_TIMED_OUT" });
      },
    },
  });
  try {
    const res = await winProbe.handlers.get("check-updates")(null, { force: true });
    assert.equal(probedUrls.length, 1);
    assert.match(probedUrls[0], /^https:\/\/github\.com\/Tsukumi233\/aula-neos75-screen\/releases\/latest$/);
    assert.deepEqual(seenFeeds, ["keyboard.test.invalid"], "electron-updater must go straight to mirror when GitHub probe fails");
    assert.equal(res.resolvedSource, "mirror");
  } finally {
    fs.rmSync(winProbe.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // 3) Download-stage fallback: check succeeds on GitHub, download fails with ERR_CONNECTION_RESET -> retries via mirror
  const fakeDl = createFakeAutoUpdater();
  fakeDl.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.8.0",
      tag: "v1.8.0",
      files: [{ url: "Neos75Screen-Setup-1.8.0.exe", size: 100000 }],
    },
  });
  fakeDl.autoUpdater._downloadHandler = async (_token, feed) => {
    if (!feed || !feed.host) {
      throw new Error("net::ERR_CONNECTION_RESET");
    }
    fakeDl.autoUpdater.emit("update-downloaded", { version: "1.8.0" });
    return ["Neos75Screen-Setup-1.8.0.exe"];
  };
  const winDl = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fakeDl,
    env: { NEOS75_UPDATE_MIRROR_HOST: "keyboard.test.invalid" },
  });
  try {
    const mainFrame = {};
    const progressEvents = [];
    vm.runInContext("win = __testWin", Object.assign(winDl.context, {
      __testWin: {
        isDestroyed: () => false,
        webContents: { mainFrame, send: (ch, data) => { if (ch === "update-progress") progressEvents.push(data); } },
      },
    }));
    const inst = await winDl.handlers.get("install-update")({ senderFrame: mainFrame });
    assert.equal(inst.ok, true);
    assert.equal(inst.installing, true);
    assert.equal(fakeDl.calls.downloadUpdate, 2);
    assert.equal(fakeDl.calls.setFeedURL.at(-1).host, "keyboard.test.invalid");
    assert.ok(progressEvents.some(p => /切换国内镜像源重试/.test(p.message || "")));
    assert.deepEqual(fakeDl.calls.quitAndInstall, [{ isSilent: true, isForceRunAfter: true }]);
    assert.equal(vm.runInContext("getUpdateCache().resolvedSource", winDl.context), "mirror");
  } finally {
    fs.rmSync(winDl.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("macOS auto mode falls back from api.github.com to mirror API and allows opening mirror links safely", async () => {
  const { context, handlers, openedUrls, tempRoot } = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "darwin",
    arch: "arm64",
    env: { NEOS75_UPDATE_MIRROR_HOST: "keyboard.test.invalid" },
  });
  try {
    const mainFrame = {};
    vm.runInContext("win = __testWin", Object.assign(context, {
      __testWin: {
        isDestroyed: () => false,
        webContents: { mainFrame, send() {} },
      },
    }));
    const fetchedUrls = [];
    context.__fetchedUrls = fetchedUrls;
    context.__release = {
      tag_name: "v1.8.0",
      draft: false,
      prerelease: false,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0",
      body: "- 国内镜像同步",
      assets: [{
        name: "Neos75Screen-1.8.0-arm64.dmg",
        browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-arm64.dmg",
        size: 190000000,
      }],
    };
    vm.runInContext(`
      fetchJsonHttps = async url => {
        __fetchedUrls.push(url);
        if (url.startsWith("https://api.github.com/")) {
          throw new Error("请求超时");
        }
        return [__release];
      };
    `, context);

    const res = await handlers.get("check-updates")(null, { force: true });
    assert.equal(res.error, null);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.source, "auto");
    assert.equal(res.resolvedSource, "mirror");
    assert.equal(fetchedUrls.length, 2);
    assert.equal(fetchedUrls[0], "https://api.github.com/repos/Tsukumi233/aula-neos75-screen/releases?per_page=20");
    assert.equal(fetchedUrls[1], "https://keyboard.test.invalid/api/v3/repos/Tsukumi233/aula-neos75-screen/releases?per_page=20");
    assert.equal(res.downloadUrl, "https://keyboard.test.invalid/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-arm64.dmg");
    assert.equal(res.releaseUrl, "https://keyboard.test.invalid/?tag=v1.8.0");

    // open-update-link opens the mirror URLs cleanly
    await handlers.get("open-update-link")({ senderFrame: mainFrame }, "download");
    await handlers.get("open-update-link")({ senderFrame: mainFrame }, "release");
    assert.deepEqual(openedUrls, [
      "https://keyboard.test.invalid/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-arm64.dmg",
      "https://keyboard.test.invalid/?tag=v1.8.0",
    ]);

    // Untrusted third-party URLs remain rejected by canonicalReleaseUrl
    assert.equal(vm.runInContext('canonicalReleaseUrl("https://evil.invalid/Tsukumi233/aula-neos75-screen/releases")', context), null);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Windows electron-updater beta channel picks strict highest SemVer across hotfixes, stable graduations, and newer betas", async () => {
  const makeWinRelease = (tag, { prerelease = false, draft = false, body = "", manifest = "latest.yml" } = {}) => {
    const ver = tag.replace(/^v/i, "");
    const assets = [
      {
        name: `Neos75Screen-Setup-${ver}.exe`,
        browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/Neos75Screen-Setup-${ver}.exe`,
        size: 148000000,
      },
    ];
    if (manifest) {
      assets.push({
        name: manifest,
        browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/${manifest}`,
        size: 420,
      });
    }
    return {
      tag_name: tag,
      draft,
      prerelease,
      published_at: "2026-12-11T08:00:00Z",
      html_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/${tag}`,
      body,
      assets,
    };
  };

  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async feed => {
    const m = String(feed && feed.url || "").match(/\/download\/([^/]+)$/);
    assert.ok(m, `expected release-pinned generic feed URL, got ${JSON.stringify(feed)}`);
    const tag = decodeURIComponent(m[1]);
    const ver = tag.replace(/^v/i, "");
    return {
      isUpdateAvailable: true,
      updateInfo: {
        version: ver,
        releaseDate: "2026-12-11T08:00:00.000Z",
        files: [{ url: `Neos75Screen-Setup-${ver}.exe`, size: 148000000 }],
      },
    };
  };

  const { context, handlers, tempRoot } = loadMain({
    version: "1.8.0-beta.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
  });
  try {
    // 1) Hotfix v1.7.6 published AFTER v1.8.0-beta.2 (so v1.7.6 is first in feed) must NOT mask v1.8.0-beta.2
    context.__list = [
      makeWinRelease("v1.9.0-beta.1", { prerelease: true, draft: true }),
      makeWinRelease("v1.7.6", { prerelease: false, body: "- 1.7 热修" }),
      makeWinRelease("v1.8.0-beta.2", { prerelease: true, body: "- 修复 beta.1 问题" }),
      makeWinRelease("v1.8.0-beta.1", { prerelease: true }),
    ];
    vm.runInContext("fetchJsonHttps = async () => __list", context);

    const beta2 = await handlers.get("check-updates")(null, { force: true });
    assert.equal(beta2.error, null);
    assert.equal(beta2.channel, "beta");
    assert.equal(beta2.hasUpdate, true);
    assert.equal(beta2.latest, "1.8.0-beta.2");
    assert.equal(beta2.isPrerelease, true);
    assert.equal(beta2.canAutoUpdate, true);
    assert.equal(beta2.engine, "electron-updater");
    assert.match(beta2.notes, /修复 beta\.1 问题/);
    assert.equal(fake.calls.setFeedURL.at(-1).url, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.2");

    // 2) Once v1.8.0 stable ships (even if v1.7.6 is still listed before it), beta channel upgrades directly to v1.8.0 stable
    context.__list = [
      makeWinRelease("v1.7.6", { prerelease: false }),
      makeWinRelease("v1.8.0", { prerelease: false, body: "- 1.8.0 正式版" }),
      makeWinRelease("v1.8.0-beta.2", { prerelease: true }),
    ];
    const stableGrad = await handlers.get("check-updates")(null, { force: true });
    assert.equal(stableGrad.hasUpdate, true);
    assert.equal(stableGrad.latest, "1.8.0");
    assert.equal(stableGrad.isPrerelease, false);
    assert.equal(stableGrad.canAutoUpdate, true);
    assert.match(stableGrad.notes, /1\.8\.0 正式版/);
    assert.equal(fake.calls.setFeedURL.at(-1).url, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0");

    // 3) When both v1.8.0 stable and newer v1.9.0-beta.1 exist, beta channel always picks the highest SemVer (v1.9.0-beta.1)
    context.__list.push(makeWinRelease("v1.9.0-beta.1", { prerelease: true, body: "- 1.9 预览版" }));
    const nextBeta = await handlers.get("check-updates")(null, { force: true });
    assert.equal(nextBeta.hasUpdate, true);
    assert.equal(nextBeta.latest, "1.9.0-beta.1");
    assert.equal(nextBeta.isPrerelease, true);
    assert.equal(nextBeta.canAutoUpdate, true);
    assert.equal(fake.calls.setFeedURL.at(-1).url, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.9.0-beta.1");

    // 4) When already at the highest release, no redundant electron-updater manifest request is made
    const callsBefore = fake.calls.checkForUpdates;
    context.__list = [
      makeWinRelease("v1.7.6", { prerelease: false }),
      makeWinRelease("v1.8.0-beta.1", { prerelease: true }),
    ];
    const upToDate = await handlers.get("check-updates")(null, { force: true });
    assert.equal(upToDate.hasUpdate, false);
    assert.equal(upToDate.latest, "1.8.0-beta.1");
    assert.equal(upToDate.canAutoUpdate, false);
    assert.equal(fake.calls.checkForUpdates, callsBefore);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Windows beta channel auto-falls back to mirror on api.github.com 403 rate limit and on download failure", async () => {
  const fake = createFakeAutoUpdater();
  fake.autoUpdater._checkHandler = async feed => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.8.0",
      files: [{ url: "Neos75Screen-Setup-1.8.0.exe", size: 148000000 }],
    },
  });
  fake.autoUpdater._downloadHandler = async (_token, feed) => {
    if (String(feed && feed.url || "").startsWith("https://github.com/")) {
      throw new Error("net::ERR_CONNECTION_RESET");
    }
    fake.autoUpdater.emit("update-downloaded", { version: "1.8.0" });
    return ["Neos75Screen-Setup-1.8.0.exe"];
  };

  const { context, handlers, tempRoot } = loadMain({
    version: "1.8.0-beta.1",
    isPackaged: true,
    platform: "win32",
    fakeUpdater: fake,
    env: { NEOS75_UPDATE_MIRROR_HOST: "keyboard.test.invalid" },
  });
  try {
    const mainFrame = {};
    const fetchedUrls = [];
    let failGithubApi = true;
    context.__fetchedUrls = fetchedUrls;
    context.__shouldFailGhApi = () => failGithubApi;
    context.__list = [{
      tag_name: "v1.8.0",
      draft: false,
      prerelease: false,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0",
      body: "- 正式版",
      assets: [
        { name: "Neos75Screen-Setup-1.8.0.exe", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe", size: 148000000 },
        { name: "latest.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/latest.yml", size: 420 },
      ],
    }];
    vm.runInContext(`
      win = __testWin;
      fetchJsonHttps = async url => {
        __fetchedUrls.push(url);
        if (url.startsWith("https://api.github.com/") && __shouldFailGhApi()) {
          throw new Error("HTTP 403");
        }
        return __list;
      };
    `, Object.assign(context, {
      __testWin: { isDestroyed: () => false, webContents: { mainFrame, send() {} } },
    }));

    // 1) Check-stage fallback: api.github.com returns HTTP 403 -> mirror API + mirror GenericProvider
    const res = await handlers.get("check-updates")(null, { force: true });
    assert.equal(res.error, null);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.latest, "1.8.0");
    assert.equal(res.isPrerelease, false);
    assert.equal(res.resolvedSource, "mirror");
    assert.equal(fetchedUrls[0], "https://api.github.com/repos/Tsukumi233/aula-neos75-screen/releases?per_page=20");
    assert.equal(fetchedUrls[1], "https://keyboard.test.invalid/api/v3/repos/Tsukumi233/aula-neos75-screen/releases?per_page=20");
    assert.equal(fake.calls.setFeedURL.at(-1).url, "https://keyboard.test.invalid/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0");

    // 2) Download-stage fallback: GitHub check succeeds, GitHub download resets -> retries via mirror GenericProvider
    failGithubApi = false;
    await handlers.get("check-updates")(null, { force: true });
    assert.equal(fake.calls.setFeedURL.at(-1).url, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0");
    const inst = await handlers.get("install-update")({ senderFrame: mainFrame });
    assert.equal(inst.ok, true);
    assert.equal(inst.installing, true);
    assert.equal(fake.calls.downloadUpdate, 2);
    assert.equal(fake.calls.setFeedURL.at(-1).url, "https://keyboard.test.invalid/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0");
    assert.deepEqual(fake.calls.quitAndInstall, [{ isSilent: true, isForceRunAfter: true }]);
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Real electron-updater NsisUpdater + GenericProvider resolves beta->stable manifest, asset & blockmap URLs and resets to GitHubProvider on stable", async () => {
  const { NsisUpdater, CancellationToken } = require(path.join(__dirname, "../app/node_modules/electron-updater"));
  const { createUpdater } = require(path.join(__dirname, "../app/main/updater"));
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-real-eu-"));
  try {
    const requestedUrls = [];
    const fakeAppAdapter = {
      version: "1.8.0-beta.1",
      name: "neos75-screen-app",
      isPackaged: true,
      appUpdateConfigPath: path.join(tempRoot, "app-update.yml"),
      userDataPath: tempRoot,
      baseCachePath: tempRoot,
      whenReady: () => Promise.resolve(),
      onQuit() {},
      quit() {},
    };
    const au = new NsisUpdater(null, fakeAppAdapter);
    au._testOnlyOptions = { platform: "win32", isUseDifferentialDownload: true };
    au.httpExecutor = {
      async request(opts) {
        const href = `${opts.protocol || "https:"}//${opts.hostname}${opts.path}`;
        requestedUrls.push(href);
        if (opts.path.includes("/releases/download/v1.8.0/latest.yml")) {
          return [
            "version: 1.8.0",
            "files:",
            "  - url: Neos75Screen-Setup-1.8.0.exe",
            "    sha512: AAAA",
            "    size: 148000000",
            "path: Neos75Screen-Setup-1.8.0.exe",
            "sha512: AAAA",
            "releaseDate: '2026-12-12T08:00:00.000Z'",
          ].join("\n");
        }
        if (opts.path.includes("/releases/download/v1.8.0-beta.2/beta.yml")) {
          return [
            "version: 1.8.0-beta.2",
            "files:",
            "  - url: Neos75Screen-Setup-1.8.0-beta.2.exe",
            "    sha512: BBBB",
            "    size: 147900000",
            "path: Neos75Screen-Setup-1.8.0-beta.2.exe",
            "sha512: BBBB",
            "releaseDate: '2026-12-11T08:00:00.000Z'",
          ].join("\n");
        }
        if (opts.path.endsWith("/releases.atom")) {
          return `<?xml version="1.0" encoding="UTF-8"?><feed><entry><title>v1.7.5</title><link href="https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.7.5"/><content>Stable 1.7.5</content></entry></feed>`;
        }
        if (opts.path.endsWith("/releases/latest")) {
          return JSON.stringify({ tag_name: "v1.7.5" });
        }
        if (opts.path.includes("/releases/download/v1.7.5/latest.yml")) {
          return [
            "version: 1.7.5",
            "files:",
            "  - url: Neos75Screen-Setup-1.7.5.exe",
            "    sha512: CCCC",
            "    size: 147466746",
            "path: Neos75Screen-Setup-1.7.5.exe",
            "sha512: CCCC",
            "releaseDate: '2026-12-09T16:07:30.000Z'",
          ].join("\n");
        }
        throw new Error(`Unexpected request: ${href}`);
      },
    };

    let currentChannel = "beta";
    let releasesPayload = [
      {
        tag_name: "v1.7.6",
        draft: false,
        prerelease: false,
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.7.6",
        assets: [
          { name: "Neos75Screen-Setup-1.7.6.exe", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.6/Neos75Screen-Setup-1.7.6.exe", size: 147500000 },
          { name: "latest.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.7.6/latest.yml", size: 420 },
        ],
      },
      {
        tag_name: "v1.8.0",
        draft: false,
        prerelease: false,
        html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0",
        body: "- 正式版毕业",
        assets: [
          { name: "Neos75Screen-Setup-1.8.0.exe", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe", size: 148000000 },
          { name: "latest.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/latest.yml", size: 420 },
        ],
      },
    ];

    const updater = createUpdater({
      app: { getVersion: () => "1.8.0-beta.1" },
      fs,
      path,
      https: require("node:https"),
      processObj: { arch: "x64", env: {}, resourcesPath: tempRoot },
      WINDOWS: true,
      MAC: false,
      PACKAGED: true,
      FAKE: false,
      SHOTS: null,
      dataDir: () => tempRoot,
      isFirmwareLockActive: () => false,
      stopService: async () => {},
      getWindow: () => null,
      setQuitting: () => {},
      getUpdateChannel: () => currentChannel,
      getUpdateSource: () => "github",
      callFetchJsonHttps: async () => releasesPayload,
      loadAutoUpdater: () => ({ autoUpdater: au, CancellationToken }),
    });

    // 1) Beta channel with out-of-order v1.7.6 before v1.8.0 -> real GenericProvider resolves v1.8.0 + blockmap URLs
    const grad = await updater.checkForUpdates({ force: true });
    assert.equal(grad.error, null);
    assert.equal(grad.hasUpdate, true);
    assert.equal(grad.latest, "1.8.0");
    assert.equal(grad.isPrerelease, false);
    assert.equal(grad.canAutoUpdate, true);
    assert.match(grad.notes, /正式版毕业/);
    assert.ok(requestedUrls.some(u => u.includes("/releases/download/v1.8.0/latest.yml")));
    const provider = au.updateInfoAndProvider.provider;
    assert.equal(provider.isUseMultipleRangeRequest, false, "S3/GitHub generic feed must disable multi-range requests");
    const files = provider.resolveFiles(au.updateInfoAndProvider.info);
    assert.equal(files[0].url.href, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe");
    const [oldBm, newBm] = provider.getBlockMapFiles(files[0].url, "1.8.0-beta.1", "1.8.0");
    assert.equal(oldBm.href, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.1/Neos75Screen-Setup-1.8.0-beta.1.exe.blockmap");
    assert.equal(newBm.href, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0.exe.blockmap");

    // 2) Beta release with only beta.yml -> GenericProvider uses channel:"beta" without enabling allowDowngrade
    releasesPayload = [{
      tag_name: "v1.8.0-beta.2",
      draft: false,
      prerelease: true,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0-beta.2",
      assets: [
        { name: "Neos75Screen-Setup-1.8.0-beta.2.exe", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.2/Neos75Screen-Setup-1.8.0-beta.2.exe", size: 147900000 },
        { name: "beta.yml", browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0-beta.2/beta.yml", size: 420 },
      ],
    }];
    const betaOnly = await updater.checkForUpdates({ force: true });
    assert.equal(betaOnly.hasUpdate, true);
    assert.equal(betaOnly.latest, "1.8.0-beta.2");
    assert.equal(au.allowDowngrade, false);
    assert.ok(requestedUrls.some(u => u.includes("/releases/download/v1.8.0-beta.2/beta.yml")));

    // 3) Switching to stable resets feed to GitHubProvider (/releases/latest) and reports aheadOfStable without downgrade
    currentChannel = "stable";
    const stableCheck = await updater.checkForUpdates({ force: true });
    assert.equal(stableCheck.error, null);
    assert.equal(stableCheck.channel, "stable");
    assert.equal(stableCheck.latest, "1.7.5");
    assert.equal(stableCheck.hasUpdate, false);
    assert.equal(stableCheck.aheadOfStable, true);
    assert.equal(au.allowPrerelease, false);
    assert.equal(au.allowDowngrade, false);
    assert.ok(requestedUrls.some(u => u.endsWith("/releases/latest")));
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("multi-arch updater matches exact CPU architecture on Windows & macOS, preserves legacy x64 fallback, and blocks cross-arch installs", async () => {
  const {
    extractVersionFromInstallerName,
    detectInstallerArch,
    selectManifestExeForArch,
  } = require(path.join(__dirname, "../app/main/updater"));

  // Version & arch extraction from multi-arch and legacy installer names
  assert.equal(extractVersionFromInstallerName("Neos75Screen-Setup-1.8.0-x64.exe"), "1.8.0");
  assert.equal(extractVersionFromInstallerName("Neos75Screen-Setup-1.8.0-beta.2-arm64.exe"), "1.8.0-beta.2");
  assert.equal(extractVersionFromInstallerName("Neos75Screen-Setup-1.7.5.exe"), "1.7.5");
  assert.equal(detectInstallerArch("Neos75Screen-Setup-1.8.0-x64.exe"), "x64");
  assert.equal(detectInstallerArch("Neos75Screen-Setup-1.8.0-beta.2-arm64.exe"), "arm64");
  assert.equal(detectInstallerArch("Neos75Screen-Setup-1.7.5.exe"), null);

  const multiFiles = [
    { url: "Neos75Screen-Setup-1.8.0-x64.exe", size: 147000000 },
    { url: "Neos75Screen-Setup-1.8.0-arm64.exe", size: 145000000 },
  ];
  assert.equal(selectManifestExeForArch(multiFiles, null, "x64").url, "Neos75Screen-Setup-1.8.0-x64.exe");
  assert.equal(selectManifestExeForArch(multiFiles, null, "arm64").url, "Neos75Screen-Setup-1.8.0-arm64.exe");
  const x64OnlyFiles = [{ url: "Neos75Screen-Setup-1.8.0-x64.exe", size: 147000000 }];
  assert.equal(selectManifestExeForArch(x64OnlyFiles, null, "arm64"), null);
  const legacyFiles = [{ url: "Neos75Screen-Setup-1.7.5.exe", size: 147000000 }];
  assert.equal(selectManifestExeForArch(legacyFiles, null, "x64").url, "Neos75Screen-Setup-1.7.5.exe");
  assert.equal(selectManifestExeForArch(legacyFiles, null, "arm64"), null);

  // 1) Windows arm64 selects -arm64.exe from multi-arch manifest and refuses x64-only manifest
  const fakeArm = createFakeAutoUpdater();
  let manifestFiles = multiFiles;
  fakeArm.autoUpdater._checkHandler = async () => ({
    isUpdateAvailable: true,
    updateInfo: {
      version: "1.8.0",
      tag: "v1.8.0",
      files: manifestFiles,
    },
  });
  const winArm = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "win32",
    arch: "arm64",
    fakeUpdater: fakeArm,
  });
  try {
    const okRes = await winArm.handlers.get("check-updates")(null, { force: true });
    assert.equal(okRes.hasUpdate, true);
    assert.equal(okRes.canAutoUpdate, true);
    assert.equal(okRes.arch, "arm64");
    assert.equal(okRes.assetName, "Neos75Screen-Setup-1.8.0-arm64.exe");
    assert.equal(okRes.assetSize, 145000000);
    assert.equal(okRes.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-Setup-1.8.0-arm64.exe");

    // When manifest only lists x64, arm64 MUST NOT install or report an installable update
    manifestFiles = x64OnlyFiles;
    const blockedRes = await winArm.handlers.get("check-updates")(null, { force: true });
    assert.equal(blockedRes.hasUpdate, false);
    assert.equal(blockedRes.canAutoUpdate, false);
    assert.equal(blockedRes.assetMissingForArch, true);
    assert.equal(blockedRes.downloadUrl, null);
    assert.equal(blockedRes.assetName, null);
  } finally {
    fs.rmSync(winArm.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // 2) macOS x64 matches -x64.dmg and refuses arm64-only releases cleanly
  const macX64 = loadMain({
    version: "1.7.5",
    isPackaged: true,
    platform: "darwin",
    arch: "x64",
  });
  try {
    macX64.context.__release = {
      tag_name: "v1.8.0",
      draft: false,
      prerelease: false,
      html_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.0",
      assets: [
        {
          name: "Neos75Screen-1.8.0-arm64.dmg",
          browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-arm64.dmg",
          size: 185000000,
        },
      ],
    };
    vm.runInContext("fetchJsonHttps = async () => [__release]", macX64.context);

    const armOnly = await macX64.handlers.get("check-updates")(null, { force: true });
    assert.equal(armOnly.hasUpdate, false);
    assert.equal(armOnly.assetMissingForArch, true);
    assert.equal(armOnly.downloadUrl, null);

    macX64.context.__release.assets.push({
      name: "Neos75Screen-1.8.0-x64.dmg",
      browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-x64.dmg",
      size: 192000000,
    });
    const withIntel = await macX64.handlers.get("check-updates")(null, { force: true });
    assert.equal(withIntel.hasUpdate, true);
    assert.equal(withIntel.assetMissingForArch, false);
    assert.equal(withIntel.arch, "x64");
    assert.equal(withIntel.assetName, "Neos75Screen-1.8.0-x64.dmg");
    assert.equal(withIntel.downloadUrl, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.0/Neos75Screen-1.8.0-x64.dmg");
  } finally {
    fs.rmSync(macX64.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("Windows-only and macOS-only releases stay isolated: each OS ignores other-platform releases across stable, beta, and real electron-updater", async () => {
  const { releaseHasPlatformAssets, selectLatestReleaseFromList, createUpdater } = require(path.join(__dirname, "../app/main/updater"));
  const { NsisUpdater, CancellationToken } = require(path.join(__dirname, "../app/node_modules/electron-updater"));

  const makeRelease = (tag, { prerelease = false, win = false, mac = false, yml = "latest.yml", body = "" } = {}) => {
    const ver = tag.replace(/^v/i, "");
    const assets = [];
    if (win) {
      assets.push(
        { name: `Neos75Screen-Setup-${ver}-x64.exe`, browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/Neos75Screen-Setup-${ver}-x64.exe`, size: 150000000 },
        { name: `Neos75Screen-Setup-${ver}-arm64.exe`, browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/Neos75Screen-Setup-${ver}-arm64.exe`, size: 145000000 },
      );
      if (yml) {
        assets.push({ name: yml, browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/${yml}`, size: 420 });
      }
    }
    if (mac) {
      assets.push(
        { name: `Neos75Screen-${ver}-arm64.dmg`, browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/Neos75Screen-${ver}-arm64.dmg`, size: 170000000 },
        { name: `Neos75Screen-${ver}-x64.dmg`, browser_download_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/download/${tag}/Neos75Screen-${ver}-x64.dmg`, size: 176000000 },
      );
    }
    return {
      tag_name: tag,
      draft: false,
      prerelease,
      published_at: "2026-12-11T10:00:00Z",
      html_url: `https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/${tag}`,
      body,
      assets,
    };
  };

  const rel181Dual = makeRelease("v1.8.1", { win: true, mac: true, body: "- 双平台 1.8.1" });
  const rel182Win = makeRelease("v1.8.2", { win: true, mac: false, body: "- Windows 专项更新" });
  const rel183Mac = makeRelease("v1.8.3", { win: false, mac: true, body: "- macOS 专项更新" });
  const rel184WinBeta = makeRelease("v1.8.4-beta.1", { prerelease: true, win: true, mac: false, yml: "beta.yml" });
  const rel184MacBeta = makeRelease("v1.8.4-beta.2", { prerelease: true, win: false, mac: true });

  // Pure helper checks
  assert.equal(releaseHasPlatformAssets(rel182Win, { mac: false }), true);
  assert.equal(releaseHasPlatformAssets(rel182Win, { mac: true }), false);
  assert.equal(releaseHasPlatformAssets(rel183Mac, { mac: true }), true);
  assert.equal(releaseHasPlatformAssets(rel183Mac, { mac: false }), false);
  assert.equal(selectLatestReleaseFromList([rel182Win, rel181Dual], { stableOnly: true, mac: true }).tag_name, "v1.8.1");
  assert.equal(selectLatestReleaseFromList([rel183Mac, rel182Win, rel181Dual], { stableOnly: true, mac: false }).tag_name, "v1.8.2");

  // 1) Windows-only v1.8.2 + v1.8.4-beta.1 must NOT notify or affect macOS users
  const macUpToDate = loadMain({ version: "1.8.1", isPackaged: true, platform: "darwin", arch: "arm64" });
  try {
    macUpToDate.context.__list = [rel184WinBeta, rel182Win, rel181Dual];
    vm.runInContext("fetchJsonHttps = async () => __list", macUpToDate.context);

    const stableRes = await macUpToDate.handlers.get("check-updates")(null, { force: true });
    assert.equal(stableRes.error, null);
    assert.equal(stableRes.hasUpdate, false);
    assert.equal(stableRes.assetMissingForArch, false);
    assert.equal(stableRes.latest, "1.8.1");

    // Even in beta channel, a Windows-only beta does not affect macOS
    macUpToDate.handlers.get("set-app-settings")(null, { updateChannel: "beta" });
    const betaRes = await macUpToDate.handlers.get("check-updates")(null, { force: true });
    assert.equal(betaRes.error, null);
    assert.equal(betaRes.hasUpdate, false);
    assert.equal(betaRes.assetMissingForArch, false);
    assert.equal(betaRes.latest, "1.8.1");

    // If only Windows releases exist in the fetched list, macOS stays cleanly up-to-date without error
    macUpToDate.context.__list = [rel182Win];
    macUpToDate.handlers.get("set-app-settings")(null, { updateChannel: "stable" });
    const winOnlyListRes = await macUpToDate.handlers.get("check-updates")(null, { force: true });
    assert.equal(winOnlyListRes.error, null);
    assert.equal(winOnlyListRes.hasUpdate, false);
    assert.equal(winOnlyListRes.assetMissingForArch, false);
    assert.equal(winOnlyListRes.latest, "1.8.1");
  } finally {
    fs.rmSync(macUpToDate.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // 2) macOS lagging on v1.8.0 still upgrades to v1.8.1 even after Windows-only v1.8.2 ships,
  //    and paginates to page=2 when page 1 has 20 Windows-only releases
  const macLag = loadMain({ version: "1.8.0", isPackaged: true, platform: "darwin", arch: "arm64" });
  try {
    const page1 = Array.from({ length: 20 }, (_, i) => makeRelease(`v1.8.${21 - i}`, { win: true, mac: false }));
    const seenUrls = [];
    macLag.context.__seen = seenUrls;
    macLag.context.__page1 = page1;
    macLag.context.__page2 = [rel181Dual];
    vm.runInContext(`
      fetchJsonHttps = async url => {
        __seen.push(url);
        return url.includes("&page=2") ? __page2 : __page1;
      };
    `, macLag.context);

    const res = await macLag.handlers.get("check-updates")(null, { force: true });
    assert.equal(res.error, null);
    assert.equal(res.hasUpdate, true);
    assert.equal(res.latest, "1.8.1");
    assert.equal(res.assetName, "Neos75Screen-1.8.1-arm64.dmg");
    assert.equal(seenUrls.length, 2);
    assert.match(seenUrls[1], /page=2/);
  } finally {
    fs.rmSync(macLag.tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }

  // 3) Reverse direction with REAL electron-updater NsisUpdater:
  //    GitHub Latest is macOS-only v1.8.3 (no latest.yml), while Windows has v1.8.2 (with latest.yml)
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-real-eu-split-"));
  try {
    fs.writeFileSync(
      path.join(tempRoot, "app-update.yml"),
      "provider: github\nowner: Tsukumi233\nrepo: aula-neos75-screen\n",
      "utf8",
    );
    const requestedUrls = [];
    const makeRealAu = currentVer => {
      const fakeAppAdapter = {
        version: currentVer,
        name: "neos75-screen-app",
        isPackaged: true,
        appUpdateConfigPath: path.join(tempRoot, "app-update.yml"),
        userDataPath: tempRoot,
        baseCachePath: tempRoot,
        whenReady: () => Promise.resolve(),
        onQuit() {},
        quit() {},
      };
      const au = new NsisUpdater(null, fakeAppAdapter);
      au._testOnlyOptions = { platform: "win32", isUseDifferentialDownload: true };
      au.httpExecutor = {
        async request(opts) {
          const href = `${opts.protocol || "https:"}//${opts.hostname}${opts.path}`;
          requestedUrls.push(href);
          if (opts.path.endsWith("/releases.atom")) {
            return `<?xml version="1.0" encoding="UTF-8"?><feed><entry><title>v1.8.3</title><link href="https://github.com/Tsukumi233/aula-neos75-screen/releases/tag/v1.8.3"/><content>macOS only</content></entry></feed>`;
          }
          if (opts.path.endsWith("/releases/latest")) {
            return JSON.stringify({ tag_name: "v1.8.3" });
          }
          if (opts.path.includes("/releases/download/v1.8.3/latest.yml")) {
            const { HttpError } = require(path.join(__dirname, "../app/node_modules/builder-util-runtime"));
            throw new HttpError(404, "Not Found");
          }
          if (opts.path.includes("/releases/download/v1.8.2/latest.yml")) {
            return [
              "version: 1.8.2",
              "files:",
              "  - url: Neos75Screen-Setup-1.8.2-x64.exe",
              "    sha512: WWWW",
              "    size: 150000000",
              "  - url: Neos75Screen-Setup-1.8.2-arm64.exe",
              "    sha512: AAAA",
              "    size: 145000000",
              "path: Neos75Screen-Setup-1.8.2-x64.exe",
              "sha512: WWWW",
              "releaseDate: '2026-12-11T10:00:00.000Z'",
            ].join("\n");
          }
          throw new Error(`Unexpected request: ${href}`);
        },
      };
      return au;
    };

    // 3a) Windows already on v1.8.2: macOS-only v1.8.3 (stable) and v1.8.4-beta.2 (beta) cause zero notice / zero error
    let currentChannel = "stable";
    const au182 = makeRealAu("1.8.2");
    const upd182 = createUpdater({
      app: { getVersion: () => "1.8.2" },
      fs,
      path,
      https: require("node:https"),
      processObj: { arch: "x64", env: {}, resourcesPath: tempRoot },
      WINDOWS: true,
      MAC: false,
      PACKAGED: true,
      FAKE: false,
      SHOTS: null,
      dataDir: () => tempRoot,
      isFirmwareLockActive: () => false,
      stopService: async () => {},
      getWindow: () => null,
      setQuitting: () => {},
      getUpdateChannel: () => currentChannel,
      getUpdateSource: () => "github",
      callFetchJsonHttps: async () => [rel184MacBeta, rel183Mac, rel182Win, rel181Dual],
      loadAutoUpdater: () => ({ autoUpdater: au182, CancellationToken }),
    });
    const winStableSame = await upd182.checkForUpdates({ force: true });
    assert.equal(winStableSame.error, null);
    assert.equal(winStableSame.hasUpdate, false);
    assert.equal(winStableSame.assetMissingForArch, false);
    assert.equal(winStableSame.latest, "1.8.2");

    currentChannel = "beta";
    const winBetaSame = await upd182.checkForUpdates({ force: true });
    assert.equal(winBetaSame.error, null);
    assert.equal(winBetaSame.hasUpdate, false);
    assert.equal(winBetaSame.assetMissingForArch, false);
    assert.equal(winBetaSame.latest, "1.8.2");

    // 3b) Windows lagging on v1.8.1: skips macOS-only v1.8.3 and still auto-updates to Windows v1.8.2 via GenericProvider + .blockmap!
    const au181 = makeRealAu("1.8.1");
    const upd181 = createUpdater({
      app: { getVersion: () => "1.8.1" },
      fs,
      path,
      https: require("node:https"),
      processObj: { arch: "x64", env: {}, resourcesPath: tempRoot },
      WINDOWS: true,
      MAC: false,
      PACKAGED: true,
      FAKE: false,
      SHOTS: null,
      dataDir: () => tempRoot,
      isFirmwareLockActive: () => false,
      stopService: async () => {},
      getWindow: () => null,
      setQuitting: () => {},
      getUpdateChannel: () => "stable",
      getUpdateSource: () => "github",
      callFetchJsonHttps: async () => [rel183Mac, rel182Win, rel181Dual],
      loadAutoUpdater: () => ({ autoUpdater: au181, CancellationToken }),
    });
    const winUpgrade = await upd181.checkForUpdates({ force: true });
    assert.equal(winUpgrade.error, null);
    assert.equal(winUpgrade.hasUpdate, true);
    assert.equal(winUpgrade.canAutoUpdate, true);
    assert.equal(winUpgrade.autoUpdateKind, "electron-updater");
    assert.equal(winUpgrade.engine, "electron-updater");
    assert.equal(winUpgrade.latest, "1.8.2");
    assert.equal(winUpgrade.assetName, "Neos75Screen-Setup-1.8.2-x64.exe");
    assert.ok(requestedUrls.some(u => u.includes("/releases/download/v1.8.3/latest.yml")));
    assert.ok(requestedUrls.some(u => u.includes("/releases/download/v1.8.2/latest.yml")));
    const provider = au181.updateInfoAndProvider.provider;
    const files = provider.resolveFiles(au181.updateInfoAndProvider.info);
    assert.equal(files[0].url.href, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.2/Neos75Screen-Setup-1.8.2-x64.exe");
    const [oldBm, newBm] = provider.getBlockMapFiles(files[0].url, "1.8.1", "1.8.2");
    assert.equal(oldBm.href, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.1/Neos75Screen-Setup-1.8.1-x64.exe.blockmap");
    assert.equal(newBm.href, "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/v1.8.2/Neos75Screen-Setup-1.8.2-x64.exe.blockmap");
  } finally {
    fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});
