// Neos75 屏幕 — desktop app (Electron main process).
// Finds or starts the screen service (neos75d, Python SDK in ../sdk), opens the window, keeps a tray icon.
// Installed (tools/build_app.py): the service runs on the bundled Python in resources/python, built-in pages
// come from resources/design (NEOS75_ROOT), and user custom pages live in <dataDir>/design/custom (NEOS75_CUSTOM).
// Flags: --fake (service with the fake screen), --hidden (start in the tray; used for autostart),
//        --shots=DIR (take GUI screenshots into DIR and quit).
const { app, BrowserWindow, desktopCapturer, Tray, Menu, ipcMain, dialog, nativeImage, shell, clipboard, nativeTheme, net, systemPreferences, screen } = require("electron");
const path = require("path");
const fs = require("fs");
const http = require("http");
const https = require("https");
const { pathToFileURL } = require("url");
const { spawn, execFile, execFileSync } = require("child_process");
const { startRenderBridge } = require(path.join(__dirname, "main", "render"));
const { createRadioAudioController } = require(path.join(__dirname, "main", "radio-audio"));
const { createPipCaptureController } = require(path.join(__dirname, "main", "pip-capture"));
const { createFlasher, LATEST_PATCH_VERSION, LATEST_FLAGS, LATEST_FLAGS2 } = require(path.join(__dirname, "main", "flasher"));
const { firmwareReport, firmwareActivity } = require(path.join(__dirname, "main", "firmware-trace"));
const { createUpdater, isPrereleaseVersion, resolveUpdateChannel, resolveUpdateSource } = require(path.join(__dirname, "main", "updater"));
const { ensurePackagedCustomDir } = require(path.join(__dirname, "main", "custom-dir"));
const { createMacGuideController } = require(path.join(__dirname, "main", "mac-guide"));

const { confirmPlugin } = require(path.join(__dirname, "main", "plugin-consent"));
const { createMediaEvents } = require(path.join(__dirname, "main", "media-events"));

/** @type {typeof import("./main/platform")} */
const { createPlatformAdapter } = require(path.join(__dirname, "main", "platform"));
const platform = createPlatformAdapter(process.platform, {
  app, Menu, nativeImage, iconImage, appDir: __dirname, execPath: process.execPath, execFileSync, execFile, shell, systemPreferences,
});
const MAC = process.platform === "darwin";
const WINDOWS = process.platform === "win32";
const PACKAGED = app.isPackaged;
/** @type {NeosRuntime | undefined} */
const runtime = /** @type {any} */ (app).neosRuntime;
const currentVersion = () => runtime?.version || app.getVersion();
const ROOT = PACKAGED ? (runtime?.root || process.resourcesPath) : path.resolve(__dirname, "..");
const ARGS = process.argv.slice(1);
const FAKE = ARGS.includes("--fake") || process.env.NEOS75_FAKE === "1";
const HIDDEN = ARGS.includes("--hidden") || (MAC && PACKAGED && platform.loginItemSettings().wasOpenedAtLogin);
const QUIT = ARGS.includes("--quit");      // ask the running app to quit (the installer, before replacing files)
const UPDATED = ARGS.includes("--updated"); // launched right after an automatic NSIS upgrade
let pendingUpdatedNotice = UPDATED;
const SHOTS = (ARGS.find(a => a.startsWith("--shots=")) || "").slice(8) || null;
const ART = path.join(ROOT, "design", "official", "jpg");

const dataDir = () => process.env.NEOS75_HOME || (
  (SHOTS || FAKE)
    ? path.join(app.getPath("temp"), SHOTS ? "neos75-shots-data" : "neos75-fake-data")
    : path.join((WINDOWS && process.env.APPDATA) || app.getPath("appData"), "neos75screen")
);
const discoveryPath = () => path.join(dataDir(), "service.json");
const appSettingsPath = () => path.join(dataDir(), "app.json");
const updatingLockPath = () => path.join(dataDir(), "updating.lock");

/** @type {import("electron").BrowserWindow | null} */
let win = null;
/** @type {import("electron").Tray | null} */
let tray = null;
/** @type {import("child_process").ChildProcess | null} */
let child = null;
/** @type {RenderBridge | null} */
let renderBridge = null;
/** @type {ServiceInfo | null} */
let service = null;
/** @type {Promise<ServiceInfo> | null} */
let serviceReady = null;
/** @type {Promise<ServiceInfo> | null} */
let serviceRecovering = null;
let waitingForInstaller = false;
let wantShowAfterWait = false;
let appReady = false;
let quitting = false;
let installingUpdate = false;
let deliberate = false;          // stopService is ending the service: do not restart it
/** @type {NodeJS.Timeout | null} */
let autoUpdateTimer = null;
const AUTO_UPDATE_INTERVAL_MS = 6 * 60 * 60 * 1000;
/** @type {number[]} */
const crashes = [];              // times of unexpected exits, to give up on a crash loop

/** @type {Record<ThemeId, { bg: string, overlay: string, symbol: string }>} */
const THEME_CHROME = {
  hades:  { bg: "#08090b", overlay: "#0e0f13", symbol: "#d4d6dc" },
  selene: { bg: "#17191c", overlay: "#1f2227", symbol: "#e2e5ea" },
  venus:  { bg: "#e4e6ea", overlay: "#eceef2", symbol: "#2a2e35" },
  athena: { bg: "#f4f4f6", overlay: "#fafafb", symbol: "#242428" },
};
/** @param {string} pref @returns {ThemeId} */
function resolveThemeId(pref) {
  return Object.prototype.hasOwnProperty.call(THEME_CHROME, pref)
    ? /** @type {ThemeId} */ (pref)
    : (nativeTheme.shouldUseDarkColors ? "hades" : "athena");
}
/** @param {string} pref */
function resolveThemeChrome(pref) {
  return THEME_CHROME[resolveThemeId(pref)];
}
/** @type {ReturnType<typeof createMacGuideController> | null} */
let macGuide = null;
/** @type {{ accessibility?: boolean, input_monitoring?: boolean }} */
let lastMacPerms = {};

/** @param {PrivacyPane} pane */
function notifyServicePermissionRefresh(pane) {
  if (!MAC || !service) return;
  request(service.port, "POST", "/api/permissions/refresh", service.token, { pane }).catch(() => {});
}

/** @param {PlatformCapabilities | null | undefined} probe */
function syncMacPermissionTransitions(probe) {
  if (!MAC || !probe || !probe.helperReady || !probe.permissions) return;
  /** @type {PrivacyPane[]} */
  const panes = ["accessibility", "input_monitoring"];
  /** @type {PrivacyPane | null} */
  let grantedPane = null;
  for (const pane of panes) {
    const current = pane === "accessibility"
      ? probe.permissions.accessibility === true && probe.mainAccessibility !== false
      : probe.permissions[pane] === true;
    if (lastMacPerms[pane] === false && current) grantedPane = pane;
    lastMacPerms[pane] = current;
  }
  if (grantedPane) notifyServicePermissionRefresh(grantedPane);
}
/** @param {string} pref */
function applyWindowTheme(pref) {
  const id = resolveThemeId(pref);
  const c = THEME_CHROME[id];
  macGuide?.syncTheme({ id, bg: c.bg });
  if (!win || win.isDestroyed()) return;
  try { win.setBackgroundColor(c.bg); } catch { /* ignore */ }
  try { platform.applyTitleBarTheme(win, c); } catch { /* ignore */ }
}

// --- app settings (window/tray/theme/update behaviour; the service has its own settings.json) ---------
function readSavedAppSettingsFile() {
  try {
    const parsed = JSON.parse(fs.readFileSync(appSettingsPath(), "utf8"));
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch { return {}; }
}
/** @returns {{ closeToTray: boolean, hideDockWhenClosed: boolean, theme: ThemePref, uiStyle: UIStyle, autoCheckUpdates: boolean, updateChannel: UpdateChannel, updateChannelAuto: boolean, updateSource: UpdateSource, macOnboardingDone: boolean }} */
function readAppSettings() {
  const defaults = { closeToTray: true, hideDockWhenClosed: true, theme: /** @type {ThemePref} */ ("hades"), autoCheckUpdates: true };
  const parsed = readSavedAppSettingsFile();
  const hasExplicitChannel = parsed.updateChannel === "stable" || parsed.updateChannel === "beta";
  const updateChannel = resolveUpdateChannel(hasExplicitChannel ? parsed.updateChannel : null, currentVersion());
  const updateSource = resolveUpdateSource(parsed.updateSource);
  return {
    closeToTray: typeof parsed.closeToTray === "boolean" ? parsed.closeToTray : defaults.closeToTray,
    hideDockWhenClosed: typeof parsed.hideDockWhenClosed === "boolean" ? parsed.hideDockWhenClosed : defaults.hideDockWhenClosed,
    theme: typeof parsed.theme === "string" ? /** @type {ThemePref} */ (parsed.theme) : defaults.theme,
    uiStyle: parsed.uiStyle === "renaissance" ? "renaissance" : "glass",
    autoCheckUpdates: typeof parsed.autoCheckUpdates === "boolean" ? parsed.autoCheckUpdates : defaults.autoCheckUpdates,
    updateChannel,
    updateChannelAuto: !hasExplicitChannel,
    updateSource,
    macOnboardingDone: parsed.macOnboardingDone === true,
  };
}
/** @param {{ closeToTray: boolean, hideDockWhenClosed: boolean, theme: ThemePref, uiStyle: UIStyle, autoCheckUpdates: boolean, updateChannel?: UpdateChannel, updateSource?: UpdateSource, macOnboardingDone?: boolean }} s */
function writeAppSettings(s) {
  /** @type {Record<string, unknown>} */
  const out = {
    closeToTray: s.closeToTray,
    hideDockWhenClosed: s.hideDockWhenClosed,
    theme: s.theme,
    uiStyle: s.uiStyle,
    autoCheckUpdates: s.autoCheckUpdates,
  };
  if (s.updateChannel === "stable" || s.updateChannel === "beta") {
    out.updateChannel = s.updateChannel;
  }
  if (s.updateSource === "auto" || s.updateSource === "mirror" || s.updateSource === "github") {
    out.updateSource = s.updateSource;
  }
  if (s.macOnboardingDone === true) {
    out.macOnboardingDone = true;
  }
  fs.mkdirSync(dataDir(), { recursive: true });
  fs.writeFileSync(appSettingsPath(), JSON.stringify(out, null, 2));
}

// --- service ---------------------------------------------------------------------------------------------
/**
 * @param {number} port
 * @param {string} method
 * @param {string} p
 * @param {string} [token]
 * @param {unknown} [body]
 * @param {number} [timeoutMs]
 * @returns {Promise<any>}
 */
function request(port, method, p, token, body, timeoutMs = 2000) {
  return new Promise((resolve, reject) => {
    const data = body ? Buffer.from(JSON.stringify(body)) : null;
    const req = http.request({ host: "127.0.0.1", port, path: p, method, timeout: timeoutMs,
      headers: { ...(token ? { "X-Neos75-Token": token } : {}), ...(data ? { "Content-Type": "application/json", "Content-Length": data.length } : {}) } },
      res => { let s = ""; res.on("data", c => (s += c)); res.on("end", () => { try { resolve(JSON.parse(s)); } catch (e) { reject(e); } }); });
    req.on("error", reject);
    req.on("timeout", () => req.destroy(new Error("timeout")));
    if (data) req.write(data);
    req.end();
  });
}

/** @returns {Promise<ServiceInfo | null>} */
async function findService() {
  try {
    const info = JSON.parse(fs.readFileSync(discoveryPath(), "utf8"));
    const health = await request(info.port, "GET", "/api/health");
    if (health.ok && health.pid === info.pid) return info;
  } catch { /* not running */ }
  return null;
}

// written by tools/build_app.py: { version, repo, built }
function buildInfo() {
  try { return JSON.parse(fs.readFileSync(path.join(ROOT, "build-info.json"), "utf8")); } catch { return {}; }
}

function pythonPath() {
  if (MAC) return PACKAGED ? path.join(ROOT, "python", "bin", "python3") : path.join(ROOT, "sdk", ".venv", "bin", "python");
  if (PACKAGED) return path.join(ROOT, "python", "python.exe");
  const venv = path.join(ROOT, "sdk", ".venv", "Scripts", "python.exe");
  return fs.existsSync(venv) ? venv : "python";
}

function resolveCustomDir() {
  if (process.env.NEOS75_CUSTOM) return process.env.NEOS75_CUSTOM;
  if (PACKAGED) return packagedCustomDir();
  return path.join(ROOT, "design", "custom");
}

function resolveSkillPaths() {
  const skillDir = PACKAGED ? path.join(ROOT, "skill") : path.join(ROOT, ".claude", "skills", "neos75-screen");
  const skillFile = path.join(skillDir, "SKILL.md");
  const apiDoc = PACKAGED
    ? path.join(skillDir, "API.md")
    : path.join(ROOT, "sdk", "src", "neos75screen", "service", "API.md");
  const venvCtl = !PACKAGED && path.join(ROOT, "sdk", ".venv", MAC ? "bin" : "Scripts", MAC ? "screenctl" : "screenctl.exe");
  const cli = (venvCtl && fs.existsSync(venvCtl)) ? venvCtl : `"${pythonPath()}" -B -m neos75screen.service.cli`;
  return { skillDir, skillFile, apiDoc, cli, customDir: resolveCustomDir() };
}

// One prompt for every task. The skill itself decides which local references to read.
function agentPrompt() {
  const { skillDir, skillFile, apiDoc, cli, customDir } = resolveSkillPaths();
  const skill = fs.readFileSync(skillFile, "utf8").replace(/\r\n/g, "\n")
    .replace(/^---\n[\s\S]*?\n---\n+/, "")
    .replace(/\]\(([\w./-]+\.md)\)/g, (_, file) => `](<${path.resolve(skillDir, file)}>)`);
  const env = [
    `- Skill 文件：${skillFile}`,
    `- 运行 Skill 脚本的 Python：${pythonPath()}`,
    `- HTTP API 文档：${apiDoc}`,
    `- 项目工作目录：${ROOT}`,
    `- 命令行：${cli}（下文的 \`screenctl\`、\`neos75ctl\` 和 \`sdk/.venv/Scripts/neos75ctl\` 都指它）`,
    `- 自定义屏幕页面目录：${customDir}`,
  ];
  if (FAKE || SHOTS || process.env.NEOS75_HOME) env.push(`- 服务数据目录环境变量 NEOS75_HOME=${dataDir()}`);
  if (PACKAGED) {
    const vars = `NEOS75_ROOT=${ROOT} 且 NEOS75_CUSTOM=${customDir}`;
    env.push(`- 使用安装版的 CLI 或脚本前，请为子进程设置环境变量 ${vars}。`);
  }
  return [
    "请按下方 Skill 帮我操作当前连接的键盘和小屏。先运行 screenctl status --json。按我的需求主动读取对应章节链接的本机文档，references/ 和 scripts/ 路径以 Skill 所在目录为准。",
    "", "本机环境：", ...env, "", "---", "", skill.trimEnd(), "",
  ].join("\n");
}

// Keep user-authored HTML outside the install folder (under <dataDir>/design/custom) so upgrades
// and reinstalls never wipe user pages; sibling links keep ../neos, ../widgets, ../official, ../vendor working.
function packagedCustomDir() {
  return ensurePackagedCustomDir({ dataDir: dataDir(), resourcesRoot: ROOT, platform: process.platform, fs, path });
}

function serviceEnv() {
  // NEOS75_PARENT_PID: the service stops when this app ends, even when it is killed
  /** @type {NodeJS.ProcessEnv} */
  const env = { ...process.env, PYTHONIOENCODING: "utf-8", NEOS75_PARENT_PID: String(process.pid),
                OPENBLAS_NUM_THREADS: "1", OMP_NUM_THREADS: "1", MKL_NUM_THREADS: "1" };
  if (renderBridge) {
    env.NEOS75_RENDER_BRIDGE_URL = renderBridge.url;
    env.NEOS75_RENDER_BRIDGE_TOKEN = renderBridge.token;
  }
  if ((FAKE || SHOTS) && !env.NEOS75_HOME) env.NEOS75_HOME = dataDir();
  // Portable plugin pages share the same artwork and font URLs in both installation roots.
  if (!PACKAGED) packagedCustomDir();
  if (PACKAGED) {
    env.NEOS75_ROOT = ROOT;
    if (MAC) env.NEOS75_HELPERS = path.join(runtime?.helperRoot || ROOT, "helpers");
    if (MAC) env.PYTHONNOUSERSITE = "1";
    delete env.PYTHONHOME;
    delete env.PYTHONPATH;
    env.NEOS75_CUSTOM ||= packagedCustomDir();
  }
  return env;
}

/** @param {string} file */
function trimLog(file, maxBytes = 2 * 1024 * 1024, keepBytes = 1024 * 1024) {
  try {
    const st = fs.statSync(file);
    if (st.size <= maxBytes) return;
    const fd = fs.openSync(file, "r");
    const buf = Buffer.alloc(keepBytes);
    try { fs.readSync(fd, buf, 0, keepBytes, st.size - keepBytes); } finally { fs.closeSync(fd); }
    const nl = buf.indexOf(0x0a);
    fs.writeFileSync(file, nl >= 0 ? buf.subarray(nl + 1) : buf);
  } catch { /* ignore locked or missing log */ }
}

/** @returns {Promise<ServiceInfo>} */
async function ensureService() {
  let running = await findService();
  if (running && !!running.fake !== FAKE) {
    if (FAKE) throw new Error("真机屏幕服务正在运行，请使用独立数据目录或先退出它");
    // e.g. a demo service left running: the app must not show simulated data when the keyboard is wanted
    try { await request(running.port, "POST", "/api/shutdown", running.token); } catch { /* gone */ }
    for (let i = 0; i < 50 && (await findService()); i++) await new Promise(r => setTimeout(r, 200));
    running = await findService();
    if (running) throw new Error("另一个屏幕服务仍在运行（模式不同），请先退出它");
  }
  if (running) {
    if (renderBridge) {
      if (service && (running.pid !== service.pid || running.token !== service.token || running.port !== service.port)) {
        renderBridge.clearPages();
      }
      const { url, token, capabilities } = renderBridge;
      const result = await request(running.port, "POST", "/api/render/bridge", running.token, { url, token, capabilities });
      if (!result.ok) console.warn("后台服务未注册内置渲染器", result.error);
    }
    return { ...running, spawned: false };
  }
  fs.mkdirSync(dataDir(), { recursive: true });
  const logPath = path.join(dataDir(), "neos75d.log");
  trimLog(logPath);
  const log = fs.openSync(logPath, "a");
  const serviceArgs = ["-B", "-m", "neos75screen.service", ...(FAKE ? ["--fake"] : []), ...((FAKE || SHOTS) ? ["--port", "0"] : [])];
  /** @type {import("child_process").ChildProcess} */
  let proc;
  try {
    renderBridge?.clearPages();
    proc = spawn(pythonPath(), serviceArgs,
      { cwd: PACKAGED ? ROOT : path.join(ROOT, "sdk"), windowsHide: true, stdio: ["ignore", log, log],
        env: serviceEnv() });
    child = proc;
  } finally {
    try { fs.closeSync(log); } catch { /* ignore */ }
  }
  proc.once("error", error => {
    fs.appendFileSync(logPath, `${error.message}\n`);
    if (child === proc) child = null;
  });
  proc.on("exit", code => {
    if (child !== proc) return;
    child = null;
    mediaEvents.close();
    renderBridge?.clearPages();
    if (quitting || deliberate) return;
    // died on its own (2026-11-08: a native crash): start it again, unless it keeps dying
    const now = Date.now();
    crashes.push(now);
    while (crashes.length && now - crashes[0] > 10 * 60000) crashes.shift();
    if (crashes.length > 5) { if (win && !win.isDestroyed()) win.webContents.send("service-exit", code); return; }
    setTimeout(async () => {
      if (quitting || deliberate || child || installingUpdate || flasherState.active || isFirmwareLockActive()) return;
      try {
        const next = await recoverService();
        if (win && !win.isDestroyed()) win.webContents.send("service-restarted", { service: next, code });
      } catch {
        if (win && !win.isDestroyed()) win.webContents.send("service-exit", code);
      }
    }, 2000);
  });
  let elapsed = 0;
  for (let i = 0; elapsed < 20000; i++) {
    const delay = i < 4 ? 50 : i < 10 ? 100 : 200;
    await new Promise(r => setTimeout(r, delay));
    elapsed += delay;
    const info = await findService();
    if (info && !!info.fake === FAKE) return { ...info, spawned: true };
    if (child !== proc) break;
  }
  throw new Error(`屏幕服务没有启动，见 ${logPath}`);
}

const pipCapture = createPipCaptureController({ BrowserWindow, desktopCapturer, request });
const mediaEvents = createMediaEvents({
  audio: createRadioAudioController({ BrowserWindow }), pip: pipCapture,
});

/** @returns {Promise<ServiceInfo>} */
function recoverService({ resetCrashes = false, notify = false } = {}) {
  if (quitting || installingUpdate || flasherState.active || isFirmwareLockActive()) {
    return Promise.reject(new Error("当前无法重启后台服务"));
  }
  if (serviceRecovering) return serviceRecovering;
  const prev = service;
  if (resetCrashes) crashes.length = 0;
  const started = ensureService();
  serviceReady = started;
  const task = started.then(next => {
    service = { ...next, spawned: next.spawned || !!(prev && prev.spawned && prev.pid === next.pid) };
    const changed = !prev || prev.pid !== service.pid || prev.port !== service.port || prev.token !== service.token;
    if (changed && !SHOTS && desktopCapturer) mediaEvents.connect(service);
    if (notify && changed && win && !win.isDestroyed()) {
      win.webContents.send("service-restarted", { service, code: 0 });
    }
    return service;
  });
  serviceRecovering = task;
  task.finally(() => { if (serviceRecovering === task) serviceRecovering = null; }).catch(() => {});
  return task;
}

async function stopService({ force = false } = {}) {
  const target = (service && (service.spawned || force)) ? service : (force ? await findService() : null);
  if (!target) return;
  deliberate = true;
  try {
    try { await request(target.port, "POST", "/api/shutdown", target.token); } catch { /* already gone */ }
    for (let i = 0; i < 30 && child; i++) await new Promise(r => setTimeout(r, 100));
    if (child) child.kill();
    for (let i = 0; i < 30 && child; i++) await new Promise(r => setTimeout(r, 100));
  } finally {
    deliberate = false;
  }
}

// --- subsystems (built-in flasher & auto-updater) --------------------------------------------------------
/** @type {number | null} */
let flashBlocker = null;

/** @param {boolean} active */
function setFlashPowerProtection(active) {
  if (SHOTS) return;
  const { powerSaveBlocker } = require("electron");
  if (active && flashBlocker === null) {
    flashBlocker = powerSaveBlocker.start("prevent-app-suspension");
  } else if (!active && flashBlocker !== null) {
    powerSaveBlocker.stop(flashBlocker);
    flashBlocker = null;
  }
}

function listenForPowerEvents() {
  const { powerMonitor } = require("electron");
  // A resume may arrive while suspend is still releasing HID in the threaded HTTP service.
  let pending = Promise.resolve();
  /** @param {"suspend" | "resume"} event */
  function forward(event) {
    const target = service;
    if (!target || quitting || deliberate) return;
    pending = pending.then(async () => {
      if (service !== target || quitting || deliberate || !isPidAlive(target.pid)) return;
      await request(target.port, "POST", "/api/system/power", target.token, { event }, 30000);
    }).catch(error => console.warn("转发系统电源事件失败", event, error.message));
  }
  powerMonitor.on("suspend", () => forward("suspend"));
  powerMonitor.on("resume", () => forward("resume"));
}

const flasher = createFlasher({
  fs, path, spawn, shell, processObj: process,
  ROOT, PACKAGED, WINDOWS, MAC, FAKE, SHOTS, dataDir, pythonPath, getWindow: () => win,
  onPowerProtection: setFlashPowerProtection,
});
const {
  flasherState,
  isFirmwareLockActive,
  probeFirmwareStatus,
  startFirmwareJob,
  replyFirmwarePrompt,
  cancelFirmwareJob,
} = flasher;

/** @type {(url: string, timeoutMs?: number, redirects?: number) => Promise<any>} */
var fetchJsonHttps;
/** @type {(() => { autoUpdater: any, CancellationToken: any }) | undefined} */
var loadAutoUpdaterOverride;

function recoverServiceAfterFailedUpdate() {
  if (quitting || SHOTS) return;
  recoverService({ resetCrashes: true, notify: true }).catch(() => {});
}

const updater = createUpdater({
  runtime, currentVersion, restart: () => { app.relaunch({ args: ["--updated"] }); app.quit(); },
  app, fs, path, https, net, processObj: process,
  WINDOWS, MAC, PACKAGED, FAKE, SHOTS, dataDir, isFirmwareLockActive, stopService,
  isFirmwareBusy: () => !!(flasherState.active || isFirmwareLockActive()),
  getWindow: () => win,
  setQuitting: val => { quitting = val; },
  setInstallingUpdate: val => { installingUpdate = val; },
  getUpdateChannel: () => readAppSettings().updateChannel,
  getUpdateSource: () => readAppSettings().updateSource,
  onUpdateStatusChange: () => refreshTrayMenu(),
  onUpdateProgressChange: () => refreshTrayMenu(),
  onInstallFailed: () => recoverServiceAfterFailedUpdate(),
  callFetchJsonHttps: (url, timeoutMs, redirects) => fetchJsonHttps(url, timeoutMs, redirects),
  loadAutoUpdater: () => (loadAutoUpdaterOverride ? loadAutoUpdaterOverride() : require("electron-updater")),
});
fetchJsonHttps = updater.fetchJsonHttps;
const {
  RELEASES_PAGE,
  MIRROR_HOST,
  MIRROR_PAGE,
  canonicalReleaseUrl,
  getUpdateCache,
  invalidateUpdateCache,
  snapshotUpdateJob,
  checkForUpdates,
  cancelInAppUpdate,
  abortActiveUpdate,
  cleanupPendingUpdateCache,
} = updater;
var startInAppUpdate = updater.startInAppUpdate;

function syncAutoUpdateSchedule() {
  if (autoUpdateTimer) {
    clearInterval(autoUpdateTimer);
    autoUpdateTimer = null;
  }
  if (SHOTS || !readAppSettings().autoCheckUpdates) return;
  autoUpdateTimer = setInterval(() => {
    if (readAppSettings().autoCheckUpdates) checkForUpdates({ force: false, background: true }).catch(() => {});
  }, AUTO_UPDATE_INTERVAL_MS);
  if (typeof autoUpdateTimer.unref === "function") autoUpdateTimer.unref();
}

// --- window and tray -------------------------------------------------------------------------------------
/** @param {number} size */
function iconImage(size) {
  // the chrome ring of the official artwork when the UI pack is unpacked, else our own ring
  const official = path.join(ART, "sg25.jpg");
  if (fs.existsSync(official)) {
    const img = nativeImage.createFromPath(official);
    if (!img.isEmpty()) return img.crop({ x: 53, y: 3, width: 134, height: 134 }).resize({ width: size, height: size, quality: "best" });
  }
  return nativeImage.createFromPath(path.join(__dirname, "assets", "ring.png")).resize({ width: size, height: size });
}

function createWindow() {
  const chrome = resolveThemeChrome(readAppSettings().theme);
  win = new BrowserWindow({
    width: SHOTS ? 1440 : 1360, height: SHOTS ? 900 : 880, minWidth: 1120, minHeight: 720,
    backgroundColor: chrome.bg, show: !HIDDEN && !SHOTS, title: FAKE ? "Neos75 屏幕（模拟设备）" : "Neos75 屏幕", icon: iconImage(256),
    ...platform.windowChromeOptions(chrome),
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, sandbox: true,
                      offscreen: !!SHOTS && HIDDEN, backgroundThrottling: !SHOTS },
  });
  win.loadFile(path.join(__dirname, "renderer", "index.html"));
  win.on("close", e => {
    if (flasherState.writing && !SHOTS) {
      e.preventDefault();
      if (win) {
        dialog.showMessageBox(win, {
          type: "warning",
          title: "正在刷写屏幕固件",
          message: "屏幕固件正在写入、重启或自动验证，请保持连接，不要关闭软件。",
          buttons: ["知道了"],
        });
      }
      return;
    }
    // Closing the window really closes it, also to the tray: a hidden window kept its renderer and GPU memory
    // (about 100 MB) and kept fetching the live mirror. The tray opens a new one. Without "close to tray",
    // closing the window quits the app.
    if (!quitting && !SHOTS && !readAppSettings().closeToTray) { quitting = true; app.quit(); }
  });
  win.on("closed", () => {
    win = null;
    syncDockVisibility();
  });
  if (SHOTS && !HIDDEN) win.once("ready-to-show", () => { if (win) win.show(); });
}

function syncDockVisibility({ startupHidden = false } = {}) {
  if (!MAC || SHOTS || quitting) return null;
  const s = readAppSettings();
  const hasWindow = !!(win && !win.isDestroyed());
  const shouldHide = !hasWindow && !!(s.closeToTray && s.hideDockWhenClosed) && (startupHidden || appReady);
  return platform.setDockVisible(!shouldHide);
}

/** @param {number} pid */
function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return !!(e && /** @type {NodeJS.ErrnoException} */ (e).code === "EPERM");
  }
}

/** @returns {{ pid: number, version: string } | null} */
function readUpdatingLock() {
  const file = updatingLockPath();
  let raw;
  try { raw = fs.readFileSync(file, "utf8"); } catch { return null; }
  try {
    const parsed = JSON.parse(raw);
    const pid = Number(parsed && parsed.pid);
    if (isPidAlive(pid)) {
      return { pid, version: typeof parsed.version === "string" ? parsed.version : "" };
    }
  } catch { /* corrupt or stale lock */ }
  try { fs.unlinkSync(file); } catch { /* ignore */ }
  return null;
}

/** @param {number} [timeoutMs] */
async function waitForInstallerFinish(timeoutMs = 120000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline && !quitting) {
    if (!readUpdatingLock()) return true;
    await new Promise(r => setTimeout(r, 200));
  }
  return !readUpdatingLock();
}

function bringWindowToFront() {
  if (!win || win.isDestroyed()) return;
  if (typeof win.isMinimized === "function" && win.isMinimized()) win.restore();
  win.show();
  if (typeof win.moveTop === "function") win.moveTop();
  platform.bringWindowToFront(win);
}

function showWindow() {
  if (waitingForInstaller) { wantShowAfterWait = true; return; }
  const dockShown = (MAC && !SHOTS && !quitting) ? platform.setDockVisible(true) : null;
  if (!win || win.isDestroyed()) createWindow();
  bringWindowToFront();
  if (dockShown) {
    dockShown.then(() => {
      if (win && !win.isDestroyed() && !quitting && !platform.isDockHidden()) bringWindowToFront();
    }).catch(() => {});
  }
  if (!SHOTS && !child && !deliberate && !quitting && !installingUpdate && !flasherState.active && !isFirmwareLockActive()) {
    recoverService({ resetCrashes: true, notify: true }).catch(() => {});
  }
}

function openUpdateView() {
  const created = !win;
  showWindow();
  if (!win || win.isDestroyed()) return;
  if (created || win.webContents.isLoading()) {
    win.webContents.once("did-finish-load", () => {
      if (win && !win.isDestroyed()) win.webContents.send("open-update-view");
    });
  } else {
    win.webContents.send("open-update-view");
  }
}

function refreshTrayMenu() {
  if (!tray) return;
  const u = getUpdateCache();
  const p = snapshotUpdateJob();
  const baseTip = FAKE ? "Neos75 屏幕（模拟设备，未连接键盘）" : "Neos75 屏幕";
  /** @type {import("electron").MenuItemConstructorOptions[]} */
  const items = [{ label: "打开 Neos75 屏幕", click: showWindow }];
  if (p && p.active) {
    const label = p.state === "downloading"
      ? `正在下载更新（${p.total > 0 ? `${Math.round(p.percent || 0)}%` : "…"}）`
      : "正在安装更新…";
    items.push({ label, click: openUpdateView });
    tray.setToolTip(`${baseTip} · ${label}`);
  } else if (u && u.hasUpdate && u.latest) {
    const kind = u.isPrerelease ? "测试版" : "新版本";
    items.push({ label: `发现${kind} v${u.latest}（查看更新）`, click: openUpdateView });
    tray.setToolTip(`${baseTip} · 发现${kind} v${u.latest}`);
  } else {
    tray.setToolTip(baseTip);
  }
  items.push(
    { type: "separator" },
    { label: "开始显示", click: () => { if (!flasherState.active && service) request(service.port, "POST", "/api/runner/start", service.token).catch(() => {}); } },
    { label: "停止显示（释放设备）", click: () => { if (!flasherState.active && service) request(service.port, "POST", "/api/runner/stop", service.token).catch(() => {}); } },
    { type: "separator" },
    { label: "退出", click: () => { quitting = true; app.quit(); } },
  );
  tray.setContextMenu(Menu.buildFromTemplate(items));
}

function createTray() {
  tray = new Tray(platform.trayIcon());
  refreshTrayMenu();
  platform.bindTray(tray, showWindow);
}

/** @param {import("electron").IpcMainInvokeEvent} e */
function isMainWindowFrame(e) {
  return !!(win && !win.isDestroyed() && e && e.senderFrame === win.webContents.mainFrame);
}

// --- IPC -------------------------------------------------------------------------------------------------
function pluginExamples() {
  const root = path.join(ROOT, "examples");
  if (!fs.existsSync(root)) return [];
  return fs.readdirSync(root).flatMap(dir => {
    try {
      const folder = path.join(root, dir);
      const { id, name } = JSON.parse(fs.readFileSync(path.join(folder, "plugin.json"), "utf8"));
      return [{ id, name, folder }];
    } catch { return []; }
  });
}

ipcMain.handle("info", async () => {
  if (!service && serviceReady) { try { await serviceReady; } catch { /* reported in main */ } }
  const { skillFile, apiDoc, customDir } = resolveSkillPaths();
  const justUpdated = pendingUpdatedNotice;
  pendingUpdatedNotice = false;
  const appSettings = readAppSettings();
  return { service, fakeRequested: FAKE, root: ROOT, art: fs.existsSync(ART) ? pathToFileURL(ART).href : null,
           version: currentVersion(), isPrerelease: isPrereleaseVersion(currentVersion()),
           updateChannel: appSettings.updateChannel, updateSource: appSettings.updateSource, mirrorHost: MIRROR_HOST,
           dataDir: dataDir(), skillFile, apiDoc, customDir,
           examplePlugins: pluginExamples(),
           autostartSupported: platform.autostartSupported, shots: !!SHOTS, justUpdated, updateInfo: getUpdateCache(),
           updateProgress: snapshotUpdateJob(),
           latestFirmwarePatchVersion: LATEST_PATCH_VERSION, latestFirmwareFlags: LATEST_FLAGS,
           latestFirmwareFlags2: LATEST_FLAGS2 };
});
let desktopReady = false;
ipcMain.handle("desktop-ready", e => {
  if (!runtime?.trial || !isMainWindowFrame(e) || quitting) return;
  desktopReady = true;
  if (service) runtime.healthy();
});
ipcMain.handle("check-updates", (_e, opts) => checkForUpdates(opts || {}));
ipcMain.handle("install-update", e => (isMainWindowFrame(e) ? startInAppUpdate() : { ok: false, error: "未授权的调用来源" }));
ipcMain.handle("cancel-update", e => (isMainWindowFrame(e) ? cancelInAppUpdate() : { ok: false }));
ipcMain.handle("open-update-link", (e, kind) => {
  if (!isMainWindowFrame(e)) return false;
  const cached = getUpdateCache();
  let target = null;
  if (kind === "download") target = cached && canonicalReleaseUrl(cached.downloadUrl);
  else if (kind === "release") {
    const fallbackPage = readAppSettings().updateSource === "github" ? RELEASES_PAGE : MIRROR_PAGE;
    target = (cached && canonicalReleaseUrl(cached.releaseUrl)) || fallbackPage;
  }
  if (!target) return false;
  return shell.openExternal(target);
});
ipcMain.handle("open-manual", async e => {
  if (!isMainWindowFrame(e)) return false;
  // NEOS75 说明书 · https://www.aulacn.com/index/index/search.html?keyword=NEOS75
  await shell.openExternal("https://cdn2.aulacn.com/storage/20261106/yWP1793933112TjxEOw.pdf");
  return true;
});
ipcMain.handle("open-external-url", async (e, rawUrl) => {
  if (!isMainWindowFrame(e) || typeof rawUrl !== "string") return false;
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 512 || /[\s\u0000-\u001f]/.test(trimmed)) return false;
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return false;
  }
  if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password) return false;
  await shell.openExternal(parsed.toString());
  return true;
});
function readFirmwareActivity() {
  if (FAKE || SHOTS) return [];
  const report = firmwareReport(fs, path, dataDir(), currentVersion(), process.platform, null);
  return firmwareActivity(report.timeline);
}
ipcMain.handle("firmware-activity", e => isMainWindowFrame(e) ? readFirmwareActivity() : []);
ipcMain.handle("firmware-status", async e => {
  if (!isMainWindowFrame(e)) return { supported: false };
  const probe = await probeFirmwareStatus();
  return { ...probe, activity: readFirmwareActivity() };
});
ipcMain.handle("firmware-export-trace", async e => {
  if (!isMainWindowFrame(e) || !win) return { ok: false, error: "未授权的调用来源" };
  try {
    const { canceled, filePath } = await dialog.showSaveDialog(win, {
      title: "导出屏幕诊断记录", defaultPath: "Neos75Screen-trace-" + Date.now() + ".json",
      filters: [{ name: "JSON", extensions: ["json"] }],
    });
    if (canceled || !filePath) return { ok: false, canceled: true };
    const live = service && await request(service.port, "GET", "/api/status", service.token).catch(() => null);
    const report = firmwareReport(fs, path, dataDir(), currentVersion(), process.platform, live?.device);
    await fs.promises.writeFile(filePath, JSON.stringify(report, null, 2) + "\n", "utf8");
    return { ok: true };
  } catch {
    return { ok: false, error: "无法保存诊断记录，请选择可写入的位置。" };
  }
});
ipcMain.handle("firmware-start", (e, opts) => {
  if (!isMainWindowFrame(e)) return { ok: false, error: "未授权的调用来源" };
  if (runtime?.trial) return { ok: false, error: "新版正在启动，请稍后重试。" };
  if (snapshotUpdateJob().active) return { ok: false, error: "正在下载或安装应用更新，请等待完成或取消后再刷写屏幕固件。" };
  return startFirmwareJob(opts || {});
});
ipcMain.handle("firmware-reply", (e, { id, action } = {}) => (isMainWindowFrame(e) ? replyFirmwarePrompt(id, action) : { ok: false }));
ipcMain.handle("firmware-cancel", e => (isMainWindowFrame(e) ? cancelFirmwareJob() : { ok: false }));
/** @param {string} sourcePath */
function importCustomHtml(sourcePath) {
  if (typeof sourcePath !== "string" || !sourcePath.trim()) {
    return { ok: false, error: "未提供 HTML 文件路径" };
  }
  const src = path.resolve(sourcePath.trim());
  if (!/\.html?$/i.test(src)) {
    return { ok: false, error: "仅支持导入 .html / .htm 网页文件" };
  }
  let stat;
  try {
    stat = fs.statSync(src);
  } catch {
    return { ok: false, error: "找不到该 HTML 文件" };
  }
  if (!stat.isFile()) return { ok: false, error: "请选择单个 HTML 文件" };
  const destDir = path.resolve(resolveCustomDir());
  fs.mkdirSync(destDir, { recursive: true });
  const sameDir = path.relative(destDir, path.dirname(src)) === "";
  if (sameDir && /\.html$/i.test(src)) {
    return { ok: true, name: path.parse(src).name, path: src, alreadyPresent: true };
  }
  const rawStem = path.parse(src).name
    .replace(/[\\/:*?"<>|#&%\s]+/g, "_")
    .replace(/^_+|_+$/g, "");
  const base = rawStem || "custom_page";
  let name = base;
  let dest = path.join(destDir, `${name}.html`);
  for (let n = 2; fs.existsSync(dest); n++) {
    name = `${base}_${n}`;
    dest = path.join(destDir, `${name}.html`);
  }
  fs.copyFileSync(src, dest);
  return { ok: true, name, path: dest, alreadyPresent: false };
}

ipcMain.handle("pick-image", async () => {
  if (!win) return null;
  const r = await dialog.showOpenDialog(win, { title: "选择图片", properties: ["openFile"],
    filters: [{ name: "图片", extensions: ["jpg", "jpeg", "png", "webp", "gif", "svg", "bmp"] }] });
  return r.canceled ? null : r.filePaths[0].replace(/\\/g, "/");
});
ipcMain.handle("pick-media", async () => {
  if (!win) return null;
  const r = await dialog.showOpenDialog(win, { title: "选择图片、动图或视频", properties: ["openFile"],
    filters: [
      { name: "图片、动图与视频", extensions: ["gif", "webp", "apng", "png", "mp4", "webm", "mov", "m4v", "mkv", "avi", "ogv", "jpg", "jpeg", "bmp", "svg"] },
      { name: "动图（GIF / WebP / APNG）", extensions: ["gif", "webp", "apng", "png"] },
      { name: "视频（MP4 / WebM / MOV / MKV）", extensions: ["mp4", "webm", "mov", "m4v", "mkv", "avi", "ogv"] },
      { name: "静态图片", extensions: ["jpg", "jpeg", "png", "webp", "bmp", "svg"] },
    ] });
  return r.canceled ? null : r.filePaths[0].replace(/\\/g, "/");
});
ipcMain.handle("import-html", async (e, filePath) => {
  if (!isMainWindowFrame(e)) return { ok: false, error: "未授权的调用来源" };
  let target = typeof filePath === "string" ? filePath.trim() : "";
  if (!target) {
    if (!win) return { ok: false, canceled: true };
    const r = await dialog.showOpenDialog(win, {
      title: "导入自定义 HTML 屏幕页面",
      properties: ["openFile"],
      filters: [{ name: "HTML 页面", extensions: ["html", "htm"] }],
    });
    if (r.canceled || !r.filePaths.length) return { ok: false, canceled: true };
    target = r.filePaths[0];
  }
  try {
    return importCustomHtml(target);
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
});
ipcMain.handle("pick-file", async (_e, extensions) => {
  const r = await dialog.showOpenDialog({ properties: ["openFile"],
    filters: extensions && extensions.length ? [{ name: "文件", extensions }] : [] });
  return r.canceled ? null : r.filePaths[0].replace(/\\/g, "/");
});
ipcMain.handle("plugin-consent", async (e, selection) => {
  if (!win || !service || !isMainWindowFrame(e)) return { error: "请先连接后台服务" };
  const current = service;
  const parent = win;
  return confirmPlugin(selection, {
    dataDir: dataDir(),
    prompt: options => dialog.showMessageBox(parent, options),
    post: (route, body) => request(current.port, "POST", route, current.token, body, 15000),
  });
});
ipcMain.handle("pick-folder", async () => {
  const r = await dialog.showOpenDialog({ properties: ["openDirectory"] });
  return r.canceled ? null : r.filePaths[0];
});
ipcMain.handle("app-settings", () => ({ ...readAppSettings(), autostart: platform.loginItemSettings().openAtLogin }));
ipcMain.handle("set-app-settings", (_e, changes) => {
  const prev = readAppSettings();
  const raw = readSavedAppSettingsFile();
  /** @type {UpdateChannel | undefined} */
  let explicitChannel = (raw.updateChannel === "stable" || raw.updateChannel === "beta") ? raw.updateChannel : undefined;
  let channelChanged = false;
  let sourceChanged = false;
  const s = {
    closeToTray: prev.closeToTray,
    hideDockWhenClosed: prev.hideDockWhenClosed,
    theme: prev.theme,
    uiStyle: prev.uiStyle,
    autoCheckUpdates: prev.autoCheckUpdates,
    updateSource: prev.updateSource,
    macOnboardingDone: prev.macOnboardingDone,
  };
  if (typeof changes.closeToTray === "boolean") s.closeToTray = changes.closeToTray;
  if (typeof changes.hideDockWhenClosed === "boolean") s.hideDockWhenClosed = changes.hideDockWhenClosed;
  if (typeof changes.autoCheckUpdates === "boolean") s.autoCheckUpdates = changes.autoCheckUpdates;
  if (typeof changes.macOnboardingDone === "boolean") s.macOnboardingDone = changes.macOnboardingDone;
  if (changes.uiStyle === "glass" || changes.uiStyle === "renaissance") s.uiStyle = changes.uiStyle;
  if (typeof changes.theme === "string" && (changes.theme === "auto" || Object.prototype.hasOwnProperty.call(THEME_CHROME, changes.theme))) {
    s.theme = /** @type {ThemePref} */ (changes.theme);
  }
  if ((changes.updateChannel === "stable" || changes.updateChannel === "beta") && !snapshotUpdateJob().active) {
    explicitChannel = changes.updateChannel;
    channelChanged = prev.updateChannel !== changes.updateChannel;
  }
  if ((changes.updateSource === "auto" || changes.updateSource === "mirror" || changes.updateSource === "github") && !snapshotUpdateJob().active) {
    sourceChanged = prev.updateSource !== changes.updateSource;
    s.updateSource = changes.updateSource;
  }
  writeAppSettings(explicitChannel ? { ...s, updateChannel: explicitChannel } : s);
  if (s.theme !== prev.theme || s.uiStyle !== prev.uiStyle) applyWindowTheme(s.theme);
  if (typeof changes.hideDockWhenClosed === "boolean" || typeof changes.closeToTray === "boolean") {
    syncDockVisibility();
  }
  if (typeof changes.autoCheckUpdates === "boolean") syncAutoUpdateSchedule();
  if (channelChanged || sourceChanged) invalidateUpdateCache();
  if (typeof changes.autostart === "boolean" && !SHOTS) {
    platform.setAutostart(changes.autostart);
  }
  return { ...readAppSettings(), autostart: platform.loginItemSettings().openAtLogin };
});
ipcMain.handle("apply-theme-chrome", (_e, theme) => { applyWindowTheme(theme); });
ipcMain.handle("show-item", (_e, p) => shell.showItemInFolder(p));
ipcMain.handle("open-path", (_e, p) => shell.openPath(p));
ipcMain.handle("copy-agent-prompt", () => { const text = agentPrompt(); clipboard.writeText(text); return text; });
ipcMain.handle("copy-text", (e, text) => {
  if (!isMainWindowFrame(e)) return { ok: false, error: "未授权的调用来源" };
  clipboard.writeText(String(text || ""));
  return { ok: true };
});
ipcMain.handle("platform-capabilities", async e => {
  if (!isMainWindowFrame(e)) return { platform: process.platform, helperReady: false, error: "未授权的调用来源" };
  const probe = await platform.platformCapabilities({ repo: ROOT, resourcesPath: runtime?.helperRoot || process.resourcesPath, packaged: PACKAGED });
  syncMacPermissionTransitions(probe);
  return probe;
});
ipcMain.handle("open-system-settings", (e, pane) => isMainWindowFrame(e)
  ? platform.openSystemSettings(pane) : { ok: false, error: "未授权的调用来源" });
ipcMain.handle("request-system-permission", (e, pane) => isMainWindowFrame(e)
  ? platform.requestSystemPermission(pane, { repo: ROOT, resourcesPath: runtime?.helperRoot || process.resourcesPath, packaged: PACKAGED })
  : { ok: false, error: "未授权的调用来源" });
ipcMain.handle("open-permission-guide", (e, pane) => {
  if (!isMainWindowFrame(e)) return { ok: false, error: "未授权的调用来源" };
  if (!MAC || !macGuide) return { ok: false, error: "仅支持 macOS" };
  return macGuide.open(pane);
});
ipcMain.handle("restart-service", () => recoverService({ resetCrashes: true }));
ipcMain.handle("pip-refresh-sources", async e => {
  if (!isMainWindowFrame(e)) return [];
  try {
    return await pipCapture.refreshSources();
  } catch {
    return [];
  }
});

// --- screenshots (--shots=DIR) ---------------------------------------------------------------------------
let shotsFailed = false;
async function takeShots() {
  if (!SHOTS || !win) return;
  const dir = path.resolve(SHOTS);
  fs.mkdirSync(dir, { recursive: true });
  const started = Date.now();
  let count = 0;
  const debug = win.webContents.debugger;
  debug.attach("1.3");
  /** @param {string} js */
  const run = js => {
    if (!win) throw new Error("window closed");
    return win.webContents.executeJavaScript(js, true);
  };
  /** @param {string} name */
  const shot = async name => {
    if (!win) return;
    await run(`window.__shots.ready(${JSON.stringify(name)})`);
    // Request a fresh compositor snapshot. capturePage can return the previous
    // surface after a resize or a theme change, even after two animation frames.
    const { data } = await debug.sendCommand("Page.captureScreenshot", { format: "png", optimizeForSpeed: true });
    await fs.promises.writeFile(path.join(dir, name), data, "base64");
    count++;
  };
  /** @param {UIStyle} style @param {ThemeId} [theme] */
  const switchStyle = async (style, theme) => {
    const applied = await run(`document.querySelector("[name=ui-style][value=${style}]").click();
      document.documentElement.dataset.uiStyle`);
    if (applied !== style) throw new Error(`界面风格切换失败 · ${style}`);
    if (theme) await run(`window.__shots.setTheme('${theme}')`);
  };
  await win.webContents.insertCSS(`
    *, *::before, *::after { transition: none !important; animation: none !important; }
    #knob-flash { visibility: hidden !important; }
  `);
  await run("window.__shots.knob(1)");          // the screen knob turns to Page 8 (fake device)
  await shot("01-screen.png");
  await switchStyle("renaissance");
  for (const theme of ["hades", "selene", "venus", "athena"]) {
    await run(`window.__shots.setTheme('${theme}')`);
    await shot(`01-renaissance-${theme}.png`);
  }
  await run('document.querySelector("#screen-add").click()');
  await shot("01-renaissance-menu.png");
  await run('document.querySelector("#screen-add-menu").hidePopover()');
  await switchStyle("glass", "hades");
  await run('document.querySelector("#screen-add").click()');
  await shot("01-add-menu.png");
  await run('document.querySelector("#btn-browse").click()');
  await shot("04-library.png");
  await run('document.querySelector("#back-to-cycle").click()');
  await run('document.querySelector("#rules-open").click()');
  await run(`(async () => {
    for (let n = 0; n < 120 && !document.querySelector("#rules-list .slot-edit"); n++)
      await new Promise(resolve => setTimeout(resolve, 100));
  })()`);
  await shot("01-rules.png");
  await run(`document.querySelector("#rules-list .slot-edit").click();
    const changeStep = (select, value) => { select.value = value; select.dispatchEvent(new Event("change")); };
    changeStep(document.querySelector(".scene-step > select"), "saver");
    changeStep(document.querySelector("#scene-add select"), "wait");
    changeStep(document.querySelector("#scene-add select"), "off");
    document.querySelector(".saver-preview").open = true;
    document.querySelector("#scene-panel").scrollTop = 0;`);
  await shot("01-standby.png");
  await run('document.querySelector("#scene-close").click()');
  await run('document.querySelector(".rule-presets button:last-child").click()');
  await shot("01-rule-edit.png");
  await run('document.querySelector("#scene-close").click()');
  await run('document.querySelector("#rules-open").dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }))');
  const [originalWidth, originalHeight] = win.getSize();
  win.setSize(1120, 720);
  await run('window.__shots.setTheme("athena")');
  await shot("01-screen-compact.png");
  await switchStyle("renaissance");
  await shot("01-renaissance-compact.png");
  await switchStyle("glass");
  await run('document.querySelector("#rules-open").click()');
  await shot("01-rules-compact.png");
  await run(`document.querySelector("#rule-add").click();
    const drawerWidth = document.querySelector("#scene-name").getBoundingClientRect().width;
    changeStep(document.querySelector('#scene-trigger [aria-label="信号"]'), "idle");
    document.querySelector('#scene-trigger input[type=checkbox]').click();
    for (const step of ["saver", "wait", "off"]) changeStep(document.querySelector("#scene-add select"), step);
    const delay = document.querySelector(".step-interval input[aria-label=等待时间]");
    delay.value = "10"; changeStep(document.querySelector("select[aria-label=等待时间单位]"), "60");
    document.querySelector("#scene-panel").scrollTop = 0;
    if (document.querySelector("#scene-name").getBoundingClientRect().width !== drawerWidth)
      throw Error("Adding steps resized the shortcut name field");`);
  await shot("01-standby-compact.png");
  // Check the editor round trip only in the isolated screenshot profile.
  if (FAKE && !process.env.NEOS75_HOME) await run(`(async () => {
    const before = (await api("GET", "/api/settings")).automation;
    try {
      const panel = document.querySelector("#scene-panel");
      document.querySelector("#scene-save").click();
      for (let n = 0; panel.open && n < 100; n++) await new Promise(resolve => setTimeout(resolve, 50));
      if (panel.open) throw Error(panel.querySelector(".scene-error").textContent || "Shortcut save timed out");
      const saved = (await api("GET", "/api/settings")).automation.shortcuts.at(-1);
      if (saved.builtin || saved.trigger.field !== "idle_quiet" || saved.trigger.value !== "300" ||
          saved.steps.map(s => s.action).join() !== "saver,wait,off" || saved.steps[1].seconds !== 600)
        throw Error("Shortcut sequence did not round trip");
      document.querySelector("#rules-list .scene-row:last-child .slot-edit").click();
      const handles = panel.querySelectorAll(".sort-handle");
      handles[2].dispatchEvent(new KeyboardEvent("keydown", {key:"ArrowUp", bubbles:true}));
      if (panel.querySelectorAll(".scene-step > select")[1].value !== "off") throw Error("Shortcut sort failed");
      document.querySelector("#scene-close").click();
      const after = (await api("GET", "/api/settings")).automation.shortcuts.at(-1);
      if (after.steps[1].action !== "wait") throw Error("Cancelled changes persisted");
    } finally {
      S.status.settings = await api("PUT", "/api/settings", {automation:before});
    }
  })()`);
  else await run('document.querySelector("#scene-close").click()');
  await run('document.querySelector("#cycle-tab").click()');
  win.setSize(originalWidth, originalHeight);
  await run('window.__shots.setTheme("hades")');
  await run("window.__shots.openOptions()");
  await shot("02-page-options.png");
  await run("window.__shots.closeAll(); window.__shots.openLibraryItem('neos_hifi_player')");
  await shot("03-add-page.png");
  for (const page of ["neos_radio", "neos_pip", ...(process.env.NEOS75_SHOTS_PLUGIN ? ["storage_meter"] : [])]) {
    await run("window.__shots.closeAll(); window.__shots.openLibraryItem('" + page + "')");
    await shot("30-" + page + ".png");
  }
  const sampleMedia = [path.join(ART, "page2_bg.jpg"), path.join(__dirname, "assets", "ring.png")].find(p => fs.existsSync(p)) || "";
  await run(`window.__shots.closeAll(); window.__shots.openPage5(${JSON.stringify({ path: sampleMedia })})`);
  await shot("21-page5-modal.png");
  // the keyboard's pages (a simulated keyboard in --fake mode)
  await run("window.__shots.closeAll(); window.__shots.view('keys')");
  await shot("16-bindings.png");
  await run(`document.querySelector('.binding-toggle').click()`);
  await shot("19-bindings-list.png");
  await run(`document.querySelectorAll('.binding-edit')[13].scrollIntoView({ block: 'start' })`);
  await shot("20-bindings-scroll.png");
  await run(`document.querySelector('.binding-toggle').click()`);
  await run(`window.__shots.bindingSearch('静音')`);
  await shot("18-find-mute.png");
  await run(`document.querySelector('.binding-swap').click(); document.querySelector('.kb-stage [data-key="0-9"]').click()`);
  await shot("17-swap.png");
  await run("window.__shots.closeAll(); window.__shots.selectKey(4, 1)");
  await shot("05-keys.png");
  await run("window.__shots.closeAll(); window.__shots.view('knobs')");
  await run("window.__shots.selectKnob('screen', 'cw', 'kb')");
  await shot("06-knobs.png");
  await switchStyle("renaissance");
  await shot("06-renaissance-knobs.png");
  await switchStyle("glass");
  // Compare geometry in Chromium, including fractional shifts from variable fonts.
  if (FAKE) await run(`(() => {
    const find = selector => document.querySelector('.view.active ' + selector);
    function checkWidth(selector, change) {
      const before = find(selector).getBoundingClientRect();
      change();
      const after = find(selector).getBoundingClientRect();
      if (!before.width || before.x !== after.x || before.width !== after.width)
        throw Error(selector + " shifted horizontally: " + [before.x, before.width] + " -> " + [after.x, after.width]);
    }
    checkWidth(".kb-search", () => find(".kb-record").click());
    find(".kb-record").click();
    checkWidth(".knob-card", () => {
      const category = find(".kb-picker-bar select");
      category.value = "";
      category.dispatchEvent(new Event("change"));
    });
    checkWidth(".kb-layers", () => find(".kb-layers button:nth-child(2)").click());
  })()`);
  await run("window.__shots.closeAll(); window.__shots.view('macros')");
  await run("window.__shots.demoMacro()");
  await shot("07-macros.png");
  for (const [name, file] of [["advanced", "08-advanced.png"], ["lighting", "09-lighting.png"],
                              ["performance", "10-performance.png"], ["device", "11-device.png"], ["settings", "12-settings.png"]]) {
    await run(`window.__shots.closeAll(); window.__shots.view('${name}')`);
    await shot(file);
  }
  await switchStyle("renaissance", "venus");
  await shot("12-renaissance.png");
  await switchStyle("glass", "hades");
  await run(`window.__shots.selectSettings("updates");
    renderUpdateState({current:"1.11.4", latest:"1.11.5", hasUpdate:true, currentIsPrerelease:false,
      channel:"stable", autoUpdateKind:"modules", canAutoUpdate:true, downloadUrl:"https://github.com/"})`);
  await shot("12a-module-update.png");
  await run('renderUpdateState(null); window.__shots.selectSettings("advanced")');
  await shot("12b-transfer.png");
  await run('window.__shots.selectSettings("general")');
  await run('document.querySelector(".nav-item[data-view=plugins]").click()');
  await shot("31-plugins.png");
  win.setSize(1120, 720);
  await run('window.__shots.setTheme("athena")');
  await shot("31-plugins-compact.png");
  await run('document.querySelector(\'[data-entry="screen-clock"]\')?.click()');
  await shot("32-builtins.png");
  await run('document.querySelector(\'[data-entry="screen-calendar"]\')?.click()');
  await shot("32-single.png");
  for (const [id, file] of [["weather", "33-weather.png"], ["radio", "33-radio.png"],
                            ["lyrics", "33-lyrics.png"], ["media-history", "33-history.png"], ["typing", "33-typing.png"]]) {
    await run(`document.querySelector('[data-entry="screen-${id}"]').click()`);
    await shot(file);
  }
  win.setSize(originalWidth, originalHeight);
  await run("window.__shots.view('keys')");
  /** @type {ThemeId[]} */
  const finishes = ["selene", "venus", "athena", "hades"];
  for (const [i, theme] of finishes.entries()) {
    await switchStyle("glass", theme);
    await shot(`${13 + i}-theme-${theme}.png`);
    await switchStyle("renaissance");
    await shot(`13-renaissance-keys-${theme}.png`);
  }
  await switchStyle("glass");
  // Freeze the fake service at the end of the run. These are presentation
  // fixtures only, never requests to the flasher or to a download server.
  if (FAKE) {
    await run("S.events?.close(); window.__shots.view('firmware')");
    await run(`{
      S.status.service = { fake: false };
      S.status.runner = { ...S.status.runner, state: "running", visible: true, error: null, error_code: null };
      S.status.device = { state: "connected", realtime: true, build: "V1.0.3 Sep  6 2026 20:47:09",
        session_id: "1111222233334444", verification: null,
        capabilities: { proto_version: 2, patch_version: 6, flags: 255, flags2: 0x43f, dual_hid: true },
        dual_hid: { active: true, serialized: true }, display_trace: { confirmed: 120 } };
      S.fwProbe = { supported: true, platform: "win32", activity: [
        { at_ms: Date.now(), mode: "verify", version: 6, outcome: "verified", confirmed: 120, dual_confirmed: 120 },
        { at_ms: Date.now()-180000, mode: "screen", version: 6, outcome: "error", stage: "EP0 Feature", winerror: 31, confirmed: 0 },
      ] };
      firmwareCheckedAt = "16:35";
      renderStatus();
    }`);
    await shot("22-firmware.png");
    await run(`{
      S.status.device.verification = { session_id: S.status.device.session_id, state: "observing", version: 6, dual_active: true };
      renderStatus();
    }`);
    await shot("22b-firmware-observing.png");
    await run(`{
      S.status.device.verification = null;
      S.status.device.capabilities = { proto_version: 2, patch_version: 5, flags: 255, flags2: 63 };
      S.status.device.dual_hid = { active: false };
      S.fwProbe.upgrade_target = { label: "新版", build_string: "V1.0.4 Dec 15 2026 14:00:00" };
      $("#fw-whatsnew").open = true;
      renderStatus();
    }`);
    await shot("23-firmware-upgrade.png");
    await run(`{
      S.fwJob = { active: true, mode: "patch", step: 4, total: 6, targetVersion: 6, logs: [],
        prompt: { kind: "confirm_write", details: { mode: "patch", patch_version: 6, flags: 255, flags2: 0x43f,
          source_kind: "official_base_upgrade", build_string: S.fwProbe.upgrade_target.build_string,
          device_build_string: S.status.device.build } } };
      renderStatus();
    }`);
    await shot("24-firmware-confirm.png");
    await run(`{
      Object.assign(S.fwJob, { step: 6, writing: true, prompt: null, progress: { phase: "trial", percent: 65, detail: "还需约 24 秒" } });
      renderStatus();
    }`);
    await shot("25-firmware-progress.png");
    await run(`{
      window.__shots.setTheme("athena");
      delete S.fwProbe.upgrade_target;
      S.status.device.capabilities = { proto_version: 2, patch_version: 6, flags: 255, flags2: 0x43f, dual_hid: true };
      S.status.device.display_trace = { confirmed: 0 };
      S.fwJob = { active: false, mode: "verify", step: 4, total: 4, logs: [],
        result: { type: "error", code: "DISPLAY_UNVERIFIED", message: "启动后连接断开" } };
      S.fwProbe = { ...S.fwProbe, activity: [{ at_ms: Date.now(), mode: "verify", version: 6, outcome: "error",
        phase: "display", code: "DISPLAY_UNVERIFIED", checkpoint: "startup_checked" }, ...S.fwProbe.activity] };
      $("#fw-history-panel").open = true;
      renderStatus();
    }`);
    await shot("26-firmware-recovery.png");
    await run('$("#fw-history-panel").scrollIntoView({ block: "end" })');
    await shot("27-firmware-history.png");
    await run(`{
      window.__shots.setTheme("selene");
      S.status.device = { state: "idle" };
      S.status.runner = { state: "error", error_code: "SCREEN_UNSTABLE" };
      S.fwJob = null;
      S.fwProbe = { ...S.fwProbe, activity: [{ at_ms: Date.now(), mode: "screen", outcome: "error", version: 6,
        stage: "EP0 Feature 1/10", winerror: 31, lost: true, disconnectError: 1167, confirmed: 0 }, ...S.fwProbe.activity] };
      renderStatus();
      $("#views").scrollTop = 0;
      $("#fw-btn-issues").click();
    }`);
    await shot("28-firmware-disconnected.png");
    await run(`{
      $("#fw-history-panel").open = false;
      $("#views").scrollTop = 0;
      S.fwProbe.screen_driver_mismatch = "WinUSB";
      S.status.device = { state: "absent", error_code: "SCREEN_DRIVER_MISMATCH" };
      S.status.runner = { state: "waiting", error_code: "SCREEN_DRIVER_MISMATCH" };
      renderStatus();
    }`);
    await shot("29-firmware-driver.png");
    await run('window.__shots.view("screen"); renderStatus()');
    await shot("30-screen-driver.png");
  }
  debug.detach();
  console.log(`共 ${count} 张截图，耗时 ${((Date.now() - started) / 1000).toFixed(1)} 秒`);
  quitting = true;
  app.quit();
}

// --- lifecycle -------------------------------------------------------------------------------------------
// screenshots run beside an installed copy: their own profile, so the single-instance lock does not stop them
if (SHOTS) {
  app.setPath("userData", path.join(app.getPath("temp"), "neos75-shots-profile"));
} else {
  platform.configurePaths(dataDir(), process.env.NEOS75_HOME);
}
if (!runtime && !app.requestSingleInstanceLock()) {
  app.quit();
} else if (QUIT) {
  app.exit(0);                              // nothing running: exit immediately without spinning up windows
} else if (WINDOWS && PACKAGED && !FAKE && !SHOTS && (() => {
  const lock = readUpdatingLock();
  return !!(lock && lock.version && lock.version !== currentVersion());
})()) {
  app.exit(0);                              // older exe launched while a newer installer is replacing files
} else {
  app.on("second-instance", (_e, argv) => {
    if (argv.includes("--quit")) {
      quitting = true;
      renderBridge?.close();
      stopService({ force: true }).finally(() => app.exit(0));
      return;
    }
    if (argv.includes("--updated")) {
      pendingUpdatedNotice = true;
      if (WINDOWS && PACKAGED && !FAKE && !SHOTS && !waitingForInstaller) {
        setTimeout(() => { cleanupPendingUpdateCache({ justUpdated: true }).catch(() => {}); }, 1500);
      }
    }
    showWindow();
  });
  if (MAC && !SHOTS && HIDDEN) syncDockVisibility({ startupHidden: true });
  app.whenReady().then(async () => {
    if (WINDOWS && PACKAGED && !FAKE && !SHOTS && readUpdatingLock()) {
      waitingForInstaller = true;
      await waitForInstallerFinish();
      waitingForInstaller = false;
      if (quitting) return;
    }
    nativeTheme.on("updated", () => {
      const pref = readAppSettings().theme;
      if (pref === "auto") applyWindowTheme("auto");
    });
    if (MAC && !SHOTS) {
      macGuide = createMacGuideController({
        BrowserWindow,
        ipcMain,
        screen,
        app,
        nativeImage,
        shell,
        platform,
        appDir: __dirname,
        execPath: process.execPath,
        getPaths: () => ({ repo: ROOT, resourcesPath: runtime?.helperRoot || process.resourcesPath, packaged: PACKAGED }),
        getTheme: () => {
          const { theme, uiStyle } = readAppSettings();
          const id = resolveThemeId(theme);
          return { id, uiStyle, bg: THEME_CHROME[id].bg };
        },
        systemMediaStatus: async () => {
          const running = await ensureService();
          return request(running.port, "GET", "/api/media/system", running.token);
        },
        installSystemMedia: async () => {
          const running = await ensureService();
          return request(running.port, "POST", "/api/media/system", running.token, {}, 20000);
        },
        onPermissionsUpdated: probe => {
          syncMacPermissionTransitions(probe);
          if (win && !win.isDestroyed()) {
            try { win.webContents.send("mac-permissions-updated", probe); } catch { /* ignore */ }
          }
        },
      });
    }
    platform.installApplicationMenu();
    if (!SHOTS) {
      listenForPowerEvents();
      try { platform.adoptDevAutostart(buildInfo().repo); } catch { /* keep the old entry */ }
    }
    if (WINDOWS && PACKAGED && !FAKE && !SHOTS) {
      const justUpdated = UPDATED || pendingUpdatedNotice;
      setTimeout(() => { cleanupPendingUpdateCache({ justUpdated }).catch(() => {}); }, justUpdated ? 1500 : 0);
    }
    if (!SHOTS && readAppSettings().autoCheckUpdates) {
      setTimeout(() => {
        if (readAppSettings().autoCheckUpdates) checkForUpdates({ force: false, background: true }).catch(() => {});
      }, 3000);
      syncAutoUpdateSchedule();
    }
    try {
      renderBridge = await startRenderBridge({ BrowserWindow, nativeImage });
    } catch (error) {
      console.warn("内置渲染器启动失败，将使用系统浏览器", error);
    }
    if (quitting) { renderBridge?.close(); return; }
    serviceReady = recoverService({ resetCrashes: true });
    appReady = true;
    const shouldShow = !HIDDEN || SHOTS || wantShowAfterWait;
    wantShowAfterWait = false;
    if (shouldShow) {
      createWindow();   // load renderer in parallel while the service starts
      if (!SHOTS) bringWindowToFront();
    } else {
      syncDockVisibility();
    }
    try {
      await serviceReady;
    } catch (e) {
      if (!quitting && !SHOTS) {
        // Transient cold-start error (e.g. AV briefly locking python.exe): retry once before alerting.
        await new Promise(r => setTimeout(r, 2000));
        if (!quitting && !service) {
          try {
            serviceReady = recoverService({ resetCrashes: true, notify: true });
            await serviceReady;
          } catch (retryErr) {
            const msg = retryErr instanceof Error ? retryErr.message : String(retryErr);
            if (runtime?.trial) return runtime.rollback(retryErr);
            dialog.showErrorBox("Neos75 屏幕", msg);
          }
        }
      } else {
        const msg = e instanceof Error ? e.message : String(e);
        dialog.showErrorBox("Neos75 屏幕", msg);
      }
    }
    if (runtime?.trial && (!shouldShow || desktopReady) && service && !quitting) runtime.healthy();
    if (!SHOTS) platform.onActivate(showWindow);
    if (!SHOTS) createTray();
    else takeShots().catch(e => { console.error(e); shotsFailed = true; quitting = true; app.quit(); });
  });
  app.on("window-all-closed", () => { if (quitting || SHOTS) app.quit(); });
  let stopping = false;
  app.on("before-quit", e => {
    if (flasherState.writing && !SHOTS) {
      e.preventDefault();
      quitting = false;
      if (win && !win.isDestroyed()) {
        showWindow();
        dialog.showMessageBox(win, {
          type: "warning",
          title: "正在刷写屏幕固件",
          message: "屏幕固件正在写入、重启或自动验证，请保持连接，不要关闭软件。",
          buttons: ["知道了"],
        });
      }
      return;
    }
    quitting = true;
    mediaEvents.close();
    macGuide?.close();
    abortActiveUpdate();
    if (autoUpdateTimer) {
      clearInterval(autoUpdateTimer);
      autoUpdateTimer = null;
    }
    if (stopping) { e.preventDefault(); return; }
    const bridge = renderBridge;
    // The sender may still be drawing. Let the service release its pages before bridge.close().
    renderBridge = null;
    let cleanup;
    if (!installingUpdate && service) {
      if (service.spawned && child) cleanup = stopService();
      else if (bridge && !service.spawned) cleanup = request(service.port, "DELETE", "/api/render/bridge", service.token);
    }
    if (cleanup) {
      e.preventDefault();
      stopping = true;
      cleanup.catch(() => {}).finally(() => { bridge?.close(); app.exit(shotsFailed ? 1 : 0); });
    } else {
      bridge?.close();
      if (shotsFailed) app.exit(1);
    }
  });
}
