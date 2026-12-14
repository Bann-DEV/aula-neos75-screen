"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");

function loadTroubleshoot() {
  const file = path.join(ROOT, "app", "renderer", "troubleshoot.js");
  const src = fs.readFileSync(file, "utf8");
  return vm.runInNewContext(
    `${src}\n;({ LATEST_FIRMWARE_PATCH_VERSION, LATEST_FIRMWARE_FLAGS, getFirmwareUpgradeInfo, isStockScreenStatus, diagnoseScreenIssue, FAQ_CATEGORIES, FAQ_ITEMS, filterFaqItems, buildDiagnosticReport });`,
    { Date, RegExp, String, Boolean, Array, Object, Set, Math, Number },
    { filename: file }
  );
}

const ts = loadTroubleshoot();

test("diagnoseScreenIssue identifies stock firmware (current and legacy service) and clarifies ZG06 model", () => {
  const current = {
    service: { fake: false },
    device: { state: "connected", realtime: false, model: "ZG06_2.31_V2.0", build: "V1.0.3 Sep  6 2026 23:18:16" },
    runner: { state: "waiting", error: "当前为原厂固件，尚未解锁实时显示", error_code: "STOCK_FIRMWARE", frames: 0 },
  };
  const d1 = ts.diagnoseScreenIssue(current);
  assert.ok(d1);
  assert.equal(d1.code, "STOCK_FIRMWARE");
  assert.equal(d1.severity, "accent");
  assert.equal(d1.faqId, "zg06");
  assert.match(d1.summary, /ZG06_2\.31_V2\.0.*并非报错代码/);
  assert.ok(d1.actions.some(a => a.action === "firmware" && a.id === "btn-goto-firmware"));
  assert.equal(ts.isStockScreenStatus(current), true);

  // Backward compatibility: older service marked stock firmware as device.state === "error".
  const legacy = {
    service: { fake: false },
    device: { state: "error", realtime: false, model: "ZG06_2.31_V2.0", build: "V1.0.3 Sep  6 2026 23:18:16" },
    runner: { state: "waiting", error: "stock firmware: realtime display unavailable", frames: 0 },
  };
  assert.equal(ts.isStockScreenStatus(legacy), true);
  const d2 = ts.diagnoseScreenIssue(legacy);
  assert.ok(d2);
  assert.equal(d2.code, "STOCK_FIRMWARE");
  assert.equal(d2.faqId, "zg06");
});

test("diagnoseScreenIssue handles absent, booting, browser, timeout, config, unknown, healthy, and fake states", () => {
  assert.equal(ts.diagnoseScreenIssue({
    service: { fake: true },
    device: { state: "error", realtime: false, model: "ZG06_2.31_V2.0" },
    runner: { state: "error", error: "simulated" },
  }), null);

  assert.equal(ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "connected", realtime: true, model: "ZG06_2.31_V2.0" },
    runner: { state: "running", error: null, frames: 42 },
  }), null);

  assert.equal(ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "idle" },
    runner: { state: "stopped", error: null },
  }), null);

  const absent = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "absent" },
    runner: { state: "waiting", error: "键盘屏幕未连接", error_code: "DEVICE_ABSENT" },
  });
  assert.equal(absent.code, "DEVICE_ABSENT");
  assert.equal(absent.severity, "warn");
  assert.equal(absent.faqId, "wireless");

  const booting = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "connecting" },
    runner: { state: "waiting", error: "检测到屏幕，等待开机动画完成（约 20 秒）…", error_code: "SCREEN_BOOTING" },
  });
  assert.equal(booting.code, "SCREEN_BOOTING");
  assert.equal(booting.faqId, "reboot-wait");

  const noBrowser = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "connected", realtime: true, model: "ZG06_2.31_V2.0" },
    runner: { state: "waiting", error: "no browser to render pages: install Google Chrome", error_code: "BROWSER_MISSING" },
  });
  assert.equal(noBrowser.code, "BROWSER_MISSING");
  assert.equal(noBrowser.severity, "err");
  assert.equal(noBrowser.faqId, "browser");

  const crashed = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "connected", realtime: true, model: "ZG06_2.31_V2.0" },
    runner: { state: "waiting", error: "the browser exited at start (code 1)", error_code: "BROWSER_FAILED" },
  });
  assert.equal(crashed.code, "BROWSER_FAILED");
  assert.equal(crashed.faqId, "browser");

  const timeout = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "error", realtime: true, model: "ZG06_2.31_V2.0", error: "no reply to 3B 06" },
    runner: { state: "waiting", error: "no reply to 3B 06", error_code: "SCREEN_TIMEOUT" },
  });
  assert.equal(timeout.code, "SCREEN_TIMEOUT");
  assert.equal(timeout.faqId, "aula-hub");

  const badPage = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "connected", realtime: true, model: "ZG06_2.31_V2.0" },
    runner: { state: "waiting", error: "unknown widget: missing_page", error_code: "PAGE_CONFIG" },
  });
  assert.equal(badPage.code, "PAGE_CONFIG");

  const unknown = ts.diagnoseScreenIssue({
    service: { fake: false },
    device: { state: "error", model: "ZG06_2.31_V2.0" },
    runner: { state: "error", error: "unexpected boom" },
  });
  assert.equal(unknown.code, "UNKNOWN");
  assert.equal(unknown.severity, "err");
  assert.ok(unknown.actions.some(a => a.action === "copy_diag"));
});

test("FAQ search & categories cover ZG06, wireless modes, Aula Hub, Zadig, Page 5, and macOS", () => {
  assert.ok(ts.FAQ_ITEMS.length >= 10);
  const zg06 = ts.filterFaqItems("zg06");
  assert.ok(zg06.length >= 1);
  assert.equal(zg06[0].id, "zg06");

  const wireless = ts.filterFaqItems("2.4g");
  assert.ok(wireless.some(i => i.id === "wireless"));

  const zadig = ts.filterFaqItems("zadig", "firmware");
  assert.equal(zadig.length, 1);
  assert.equal(zadig[0].id, "zadig");

  const hub = ts.filterFaqItems("aula hub");
  assert.ok(hub.some(i => i.id === "aula-hub"));

  const mac = ts.filterFaqItems("xattr", "platform");
  assert.equal(mac.length, 1);
  assert.equal(mac[0].id, "macos");

  const allFw = ts.filterFaqItems("", "firmware");
  assert.ok(allFw.every(i => i.category === "firmware") && allFw.length >= 2);
});

test("buildDiagnosticReport formats copy-ready diagnostics with automatic diagnosis and recent logs", () => {
  const report = ts.buildDiagnosticReport({
    info: { version: "1.8.0-beta.1", updateChannel: "beta" },
    appSettings: { updateChannel: "beta", updateChannelAuto: true },
    platform: "win32",
    status: {
      service: { fake: false },
      device: { state: "connected", realtime: false, model: "ZG06_2.31_V2.0", build: "V1.0.3 Sep  6 2026 23:18:16" },
      runner: { state: "waiting", error: "当前为原厂固件，尚未解锁实时显示", error_code: "STOCK_FIRMWARE", frames: 0 },
    },
    kbState: { connection: "wired", protocol: 12 },
    logs: [{ time: 1762560000, message: "stock firmware detected" }],
  });
  assert.match(report, /Neos75 屏幕诊断信息/);
  assert.match(report, /1\.8\.0-beta\.1/);
  assert.match(report, /更新通道: 测试版/);
  assert.match(report, /ZG06_2\.31_V2\.0/);
  assert.match(report, /STOCK_FIRMWARE/);
  assert.match(report, /stock firmware detected/);
});

test("Renderer HTML/CSS/JS follow troubleshooting and accessible FAQ contracts", () => {
  const html = fs.readFileSync(path.join(ROOT, "app", "renderer", "index.html"), "utf8");
  const css = fs.readFileSync(path.join(ROOT, "app", "renderer", "styles.css"), "utf8");
  const appJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "app.js"), "utf8");
  const kbJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "keyboard.js"), "utf8");

  // Script load order: troubleshoot.js before keyboard.js and app.js.
  const idxTs = html.indexOf('<script src="troubleshoot.js"></script>');
  const idxKb = html.indexOf('<script src="keyboard.js"></script>');
  const idxApp = html.indexOf('<script src="app.js"></script>');
  assert.ok(idxTs > 0 && idxTs < idxKb && idxKb < idxApp);

  // Accessible FAQ view markup: <search>, visually-hidden <label>, live status, native <details>, keyboard-scrollable log region.
  assert.match(html, /data-view="faq"/);
  assert.match(html, /<search\s+class="faq-toolbar">/);
  assert.match(html, /<label\s+class="visually-hidden"\s+for="faq-search">/);
  assert.match(html, /id="faq-meta"[^>]*role="status"[^>]*aria-live="polite"/);
  assert.match(html, /id="screen-diag"/);
  assert.match(html, /id="log-lines"[^>]*role="region"[^>]*tabindex="0"/);

  // CSS: visually-hidden utility, summary focus-visible, explicit chevron indicator for custom details summary, forced-colors.
  assert.match(css, /\.visually-hidden:where\(:not\(:focus-within,\s*:active\)\)/);
  assert.match(css, /summary:focus-visible/);
  assert.match(css, /details\.faq-item\s*>\s*summary\.faq-summary::after/);
  assert.match(css, /details\.faq-item\[open\]\s*>\s*summary\.faq-summary::after/);

  // JS: explicit model prefix, fixed stock detection in renderFirmwareView, no headings inside <summary>.
  assert.match(appJs, /型号 \$\{d\.model\}/);
  assert.match(appJs, /const isStock = !sim && isStockScreenStatus\(st\);/);
  assert.match(appJs, /function renderScreenDiag\(/);
  assert.match(appJs, /function renderFaqView\(/);
  assert.match(appJs, /function openFaq\(/);
  assert.match(kbJs, /isStockScreenStatus\(st\)/);
  assert.match(kbJs, /openFaq\(/);
});

test("copy-text IPC enforces main-window frame authorization before writing clipboard", async () => {
  const src = fs.readFileSync(path.join(ROOT, "app", "main.js"), "utf8");
  const handlers = new Map();
  const mainFrame = { id: 7 };
  let copied = "";
  const fakeWin = {
    isDestroyed: () => false,
    webContents: { mainFrame, send() {} },
  };
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-copy-test-"));
  const electron = {
    app: {
      isPackaged: false,
      getVersion: () => "1.7.1",
      getPath: () => tmpDir,
      setPath() {},
      requestSingleInstanceLock: () => false,
      quit() {},
      exit() {},
      on() {},
      whenReady: () => new Promise(() => {}),
      getLoginItemSettings: () => ({ openAtLogin: false }),
      setLoginItemSettings() {},
    },
    BrowserWindow: class {},
    ipcMain: { handle: (ch, fn) => handlers.set(ch, fn) },
    dialog: { showOpenDialog: async () => ({ canceled: true, filePaths: [] }), showErrorBox() {}, showMessageBox() {} },
    Menu: { buildFromTemplate: () => ({}) },
    Tray: class {},
    nativeImage: { createFromPath: () => ({}) },
    nativeTheme: { shouldUseDarkColors: true, on() {} },
    shell: { showItemInFolder() {}, openPath: async () => "", openExternal: async () => true },
    clipboard: { writeText: t => { copied = t; } },
  };
  const mod = { exports: {} };
  const sandbox = {
    require: id => {
      if (id === "electron") return electron;
      if (id.startsWith("./")) return require(path.join(ROOT, "app", id));
      return require(id);
    },
    module: mod,
    exports: mod.exports,
    __filename: path.join(ROOT, "app", "main.js"),
    __dirname: path.join(ROOT, "app"),
    process: { ...process, argv: ["electron", "."], env: { ...process.env } },
    console, Buffer, setTimeout, clearTimeout, setInterval, clearInterval, URL,
  };
  try {
    vm.runInNewContext(src, sandbox, { filename: path.join(ROOT, "app", "main.js") });
    vm.runInNewContext("win = __fakeWin;", Object.assign(sandbox, { __fakeWin: fakeWin }));
    const copyText = handlers.get("copy-text");
    assert.ok(copyText);
    const denied = await copyText({ senderFrame: { id: 999 } }, "secret");
    assert.equal(denied.ok, false);
    assert.equal(copied, "");
    const allowed = await copyText({ senderFrame: mainFrame }, "diag report");
    assert.equal(allowed.ok, true);
    assert.equal(copied, "diag report");
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("getFirmwareUpgradeInfo detects older patch_version/flags, ignores latest/stock/fake, and stays synced with firmware", () => {
  const flasher = require(path.join(ROOT, "app", "main", "flasher.js"));
  const makePatchSrc = fs.readFileSync(path.join(ROOT, "firmware", "make_patch.py"), "utf8");
  const mVer = makePatchSrc.match(/^PATCH_VERSION\s*=\s*(\d+)/m);
  assert.ok(mVer, "firmware/make_patch.py must declare PATCH_VERSION");
  assert.equal(ts.LATEST_FIRMWARE_PATCH_VERSION, Number(mVer[1]));
  assert.equal(flasher.LATEST_PATCH_VERSION, Number(mVer[1]));

  // Older v3 realtime screen (even before fwProbe runs, and even without capabilities.flags) -> upgradeable!
  const v3NoFlags = {
    service: { fake: false },
    device: { state: "connected", realtime: true, build: "V1.0.3 Sep  6 2026 23:18:16", capabilities: { patch_version: 3, proto_version: 2 } },
  };
  const up1 = ts.getFirmwareUpgradeInfo(v3NoFlags);
  assert.ok(up1);
  assert.equal(up1.currentVersion, 3);
  assert.equal(up1.latestVersion, flasher.LATEST_PATCH_VERSION);
  assert.equal(up1.reason, "version");

  // Already on latest v4 (with exact flags or future superset flags or omitted flags) -> null.
  for (const caps of [
    { patch_version: 4, flags: 127 },
    { patch_version: 4 },
    { patch_version: 5, flags: 255 },
  ]) {
    assert.equal(ts.getFirmwareUpgradeInfo({
      service: { fake: false },
      device: { state: "connected", realtime: true, capabilities: caps },
    }), null);
  }

  // Same patch_version=4 but missing required capability flags -> flags upgrade.
  const flagsUp = ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "connected", realtime: true, capabilities: { patch_version: 4, flags: 63 } },
  });
  assert.ok(flagsUp);
  assert.equal(flagsUp.reason, "flags");

  // Official CDN base upgrade configured in probe -> detects older base build even on latest v4 patch!
  const baseProbe = {
    latest_patch_version: 4,
    latest_flags: 127,
    upgrade_target: {
      name: "beta_20261111_0021",
      label: "2026-11 内测版",
      build_string: "V1.0.3 Nov 11 2026 00:21:02",
    },
  };
  const baseUp = ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "connected", realtime: true, build: "V1.0.3 Sep  6 2026 23:18:16", capabilities: { patch_version: 4, flags: 127 } },
  }, baseProbe);
  assert.ok(baseUp);
  assert.equal(baseUp.reason, "base");
  assert.equal(baseUp.targetBuild, "V1.0.3 Nov 11 2026 00:21:02");
  assert.equal(baseUp.targetLabel, "2026-11 内测版");
  // Already on the target base build -> null!
  assert.equal(ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "connected", realtime: true, build: "V1.0.3 Nov 11 2026 00:21:02", capabilities: { patch_version: 4, flags: 127 } },
  }, baseProbe), null);

  // Fake mode, stock firmware, or disconnected -> never show upgrade banner.
  assert.equal(ts.getFirmwareUpgradeInfo({
    service: { fake: true },
    device: { state: "connected", realtime: true, capabilities: { patch_version: 2, flags: 127 } },
  }), null);
  assert.equal(ts.getFirmwareUpgradeInfo(v3NoFlags, { fake: true }), null);
  assert.equal(ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "connected", realtime: false },
  }), null);
  assert.equal(ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "absent", realtime: true, capabilities: { patch_version: 3 } },
  }), null);

  // HTML prominence contract: firmware update pill appears BEFORE software update pill in titlebar,
  // sidebar has #nav-fw-badge, and global banner uses polite status live region.
  const html = fs.readFileSync(path.join(ROOT, "app", "renderer", "index.html"), "utf8");
  const fwIdx = html.indexOf('id="tb-fw-update"');
  const appIdx = html.indexOf('id="tb-update"');
  assert.ok(fwIdx > 0 && appIdx > 0 && fwIdx < appIdx, "firmware pill must appear before software update pill in titlebar");
  assert.ok(html.includes('id="nav-fw-badge"'));
  assert.match(html, /id="fw-global-banner"[^>]*role="status"[^>]*aria-live="polite"/);
});
