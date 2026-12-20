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
    `${src}\n;({ LATEST_FIRMWARE_PATCH_VERSION, LATEST_FIRMWARE_FLAGS, LATEST_FIRMWARE_FLAGS2, getFirmwareUpgradeInfo, isStockScreenStatus, diagnoseScreenIssue, FAQ_CATEGORIES, FAQ_ITEMS, filterFaqItems, buildDiagnosticReport });`,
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
  for (const device of [{ state: "absent" }, { state: "connecting" }, { state: "connected", realtime: true }]) {
    assert.equal(ts.isStockScreenStatus({ ...current, device }), false, "a stale runner error cannot identify the screen");
  }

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

test("paused reconnects take precedence over stale absent, stock, and update indications", () => {
  for (const device of [{ state: "absent" }, { state: "connected", realtime: false },
    { state: "connected", realtime: true, capabilities: { patch_version: 5 } }]) {
    const status = { service: {}, device, runner: { state: "error", error_code: "SCREEN_UNSTABLE" } };
    const diagnosis = ts.diagnoseScreenIssue(status);
    assert.equal(diagnosis.code, "SCREEN_UNSTABLE");
    assert.match(diagnosis.summary, /保持供电.*稳定.*手动/);
    assert.deepEqual(Array.from(diagnosis.actions, x => x.action), ["firmware", "log"]);
    assert.match(diagnosis.summary, /验证显示.*不刷写/);
    assert.equal(ts.isStockScreenStatus(status), false);
    assert.equal(ts.getFirmwareUpgradeInfo(status), null);
  }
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
  const trial = ts.diagnoseScreenIssue({
    runner: { state: "waiting", error: "检测到屏幕，等待启动稳定（约 85 秒）…", error_code: "SCREEN_BOOTING" },
  });
  assert.match(trial.shortStatus, /85 秒/);
  assert.doesNotMatch([trial.idleText, trial.summary, ...trial.steps].join(" "), /20 秒|30 秒|重启显示/);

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

test("a misbound normal screen gets recovery steps before generic USB cable advice", () => {
  const diag = ts.diagnoseScreenIssue({ device: { state: "absent", error_code: "SCREEN_DRIVER_MISMATCH" },
    runner: { state: "waiting" } });
  assert.equal(diag.faqId, "screen-driver");
  assert.ok(diag.actions.some(a => a.action === "firmware" && a.label.includes("救砖")));
  const faq = ts.filterFaqItems("恢复屏幕驱动", "error").find(item => item.id === diag.faqId);
  assert.match(faq.points.join(""), /VID_5542&PID_0001.*HidUsb.*显示兼容硬件.*USB 输入设备/);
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

test("diagnostics distinguish a V6 firmware capability from runtime fallback", () => {
  const report = ts.buildDiagnosticReport({
    status: { service: {}, device: { state: "connected", realtime: true,
      capabilities: { patch_version: 6, flags2: 0x43f, dual_hid: true },
      dual_hid: { active: false, frames: 17, error: "Feature write timed out" },
    } },
  });
  assert.match(report, /屏幕补丁 V6 · 支持双通道 HID/);
  assert.match(report, /当前使用常规 HID · 双通道已显示 17 帧/);
  assert.match(report, /Feature write timed out/);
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

test("diagnostics report serialized high-speed V6 independently of BA fallback", () => {
  const report = ts.buildDiagnosticReport({
    status: { service: {}, device: { state: "connected", realtime: true,
      capabilities: { patch_version: 6, flags2: 0x43f, dual_hid: true },
      dual_hid: { active: true, serialized: true, frames: 3, error: null },
    } },
  });
  assert.match(report, /当前使用双通道 HID 兼容模式 · 双通道已显示 3 帧/);
  assert.doesNotMatch(report, /双通道回退原因/);
});

test("getFirmwareUpgradeInfo detects older patch_version/flags, ignores latest/stock/fake, and stays synced with firmware", () => {
  const flasher = require(path.join(ROOT, "app", "main", "flasher.js"));
  const makePatchSrc = fs.readFileSync(path.join(ROOT, "firmware", "make_patch.py"), "utf8");
  const mVer = makePatchSrc.match(/^PATCH_VERSION\s*=\s*(\d+)/m);
  assert.ok(mVer, "firmware/make_patch.py must declare PATCH_VERSION");
  assert.equal(ts.LATEST_FIRMWARE_PATCH_VERSION, Number(mVer[1]));
  assert.equal(flasher.LATEST_PATCH_VERSION, Number(mVer[1]));
  const mask = makePatchSrc.match(/^RELEASE_FLAGS2\s*=\s*(0x[\da-f]+)/im);
  assert.ok(mask, "firmware/make_patch.py must declare RELEASE_FLAGS2");
  assert.equal(ts.LATEST_FIRMWARE_FLAGS2, Number(mask[1]));
  assert.equal(flasher.LATEST_FLAGS2, Number(mask[1]));
  assert.equal(ts.LATEST_FIRMWARE_FLAGS, flasher.LATEST_FLAGS);

  // Older v4 realtime screen (even before fwProbe runs, and even without capabilities.flags) -> upgradeable!
  const v4NoFlags = {
    service: { fake: false },
    device: { state: "connected", realtime: true, build: "V1.0.3 Sep  6 2026 23:18:16", capabilities: { patch_version: 4, proto_version: 2 } },
  };
  const up1 = ts.getFirmwareUpgradeInfo(v4NoFlags);
  assert.ok(up1);
  assert.equal(up1.currentVersion, 4);
  assert.equal(up1.latestVersion, flasher.LATEST_PATCH_VERSION);
  assert.equal(up1.reason, "version");

  const connected = capabilities => ({
    service: { fake: false },
    device: { state: "connected", realtime: true, capabilities },
  });
  // V5 experiments include the exact dual mask. Their trial policy still requires a V6 upgrade.
  for (const flags2 of [undefined, 0x3f, 0x7f, 0xff, 0x1ff, 0x3ff, 0x43f]) {
    const update = ts.getFirmwareUpgradeInfo(connected({ patch_version: 5, flags: 255, flags2 }));
    assert.equal(update.reason, "version");
    assert.equal(update.latestVersion, 6);
    assert.equal(update.latestFlags2, 0x43f);
  }

  const current = { patch_version: 6, flags: 255, flags2: 0x43f };
  assert.equal(ts.getFirmwareUpgradeInfo(connected(current)), null);
  for (const partial of [
    { flags: 127 }, { flags2: undefined }, { flags2: 0x3f }, { flags2: 0x41f },
    { flags2: 0x47f }, { flags2: 0xc3f }, { flags2: 0x3ff, dual_hid: true },
  ]) {
    const update = ts.getFirmwareUpgradeInfo(connected({ ...current, ...partial }));
    assert.equal(update.reason, "flags");
    assert.equal(update.latestVersion, update.currentVersion);
  }
  // The actual probe takes precedence over the main-process metadata and bundled fallback.
  const info = { latestFirmwarePatchVersion: 6, latestFirmwareFlags: 255, latestFirmwareFlags2: 0x47f };
  assert.equal(ts.getFirmwareUpgradeInfo(connected(current), null, info).reason, "flags");
  assert.equal(ts.getFirmwareUpgradeInfo(connected(current), { latest_flags2: 0x43f }, info), null);

  // Official CDN base upgrade configured in probe still applies on a complete V6 patch.
  const baseProbe = {
    latest_patch_version: 6,
    latest_flags: 255,
    latest_flags2: 0x43f,
    upgrade_target: {
      name: "beta_20261111_0021",
      label: "2026-11 内测版",
      build_string: "V1.0.3 Nov 11 2026 00:21:02",
    },
  };
  const baseUp = ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "connected", realtime: true, build: "V1.0.3 Sep  6 2026 23:18:16", capabilities: current },
  }, baseProbe);
  assert.ok(baseUp);
  assert.equal(baseUp.reason, "base");
  assert.equal(baseUp.targetBuild, "V1.0.3 Nov 11 2026 00:21:02");
  assert.equal(baseUp.targetLabel, "2026-11 内测版");
  // Already on the target base build -> null!
  assert.equal(ts.getFirmwareUpgradeInfo({
    service: { fake: false },
    device: { state: "connected", realtime: true, build: "V1.0.3 Nov 11 2026 00:21:02", capabilities: current },
  }, baseProbe), null);
  for (const flags2 of [0xc3f, 0x43f, undefined]) {
    const newer = connected({ ...current, patch_version: 7, flags2 });
    newer.device.build = "future";
    assert.equal(ts.getFirmwareUpgradeInfo(newer, baseProbe), null);
  }

  // Fake mode, stock firmware, or disconnected -> never show upgrade banner.
  assert.equal(ts.getFirmwareUpgradeInfo({
    service: { fake: true },
    device: { state: "connected", realtime: true, capabilities: { patch_version: 2, flags: 127 } },
  }), null);
  assert.equal(ts.getFirmwareUpgradeInfo(v4NoFlags, { fake: true }), null);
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
