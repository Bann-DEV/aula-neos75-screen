// Cross-platform demand-driven window & browser Picture-in-Picture capture controller.
// Uses Electron's desktopCapturer to auto-detect floating PiP windows (or capture any
// user-selected window/screen) and pushes 480x360 JPEG frames to neos75d ONLY while
// the `neos_pip` page is active on the keyboard screen (0% idle CPU otherwise).
const path = require("path");

const PIP_TITLE_PATTERNS = [
  /picture[\s-]?in[\s-]?picture/i,
  /画中画/,
  /小窗播放/,
  /浮动视频/,
  /pip\s*window/i,
];

/** @param {string} name */
function isPipWindowTitle(name) {
  return PIP_TITLE_PATTERNS.some(re => re.test(String(name || "")));
}

/**
 * @param {{ BrowserWindow: typeof Electron.BrowserWindow, desktopCapturer: typeof Electron.desktopCapturer, request: Function }} deps
 */
function createPipCaptureController({ BrowserWindow, desktopCapturer, request }) {
  /** @type {Electron.BrowserWindow | null} */
  let win = null;
  let ready = false;
  let closing = false;
  /** @type {NodeJS.Timeout | null} */
  let scanTimer = null;
  /** @type {{ port: number, token: string } | null} */
  let svc = null;
  /** @type {any} */
  let pipState = null;

  async function listSources() {
    const raw = await desktopCapturer.getSources({
      types: ["window", "screen"],
      thumbnailSize: { width: 1, height: 1 },
      fetchWindowIcons: false,
    });
    return raw
      .filter(s => s && s.id && s.name && !/Neos75 (PiP|Radio) /i.test(s.name))
      .map(s => ({
        id: s.id,
        name: s.name,
        kind: s.id.startsWith("screen:") ? "screen" : "window",
        is_pip: !s.id.startsWith("screen:") && isPipWindowTitle(s.name),
      }));
  }

  function ensureWindow() {
    if (closing) return null;
    if (win && !win.isDestroyed()) return win;
    ready = false;
    win = new BrowserWindow({
      width: 480,
      height: 360,
      show: false,
      webPreferences: {
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        backgroundThrottling: false,
        webSecurity: false,
      },
    });
    win.webContents.setAudioMuted(true);
    win.webContents.on("did-finish-load", () => {
      ready = true;
      scanAndCapture().catch(() => {});
    });
    win.once("closed", () => {
      win = null;
      ready = false;
    });
    win.loadFile(path.join(__dirname, "pip-host.html")).catch(() => {});
    return win;
  }

  function stopCapture() {
    if (scanTimer) {
      clearInterval(scanTimer);
      scanTimer = null;
    }
    if (win && !win.isDestroyed()) {
      win.webContents.executeJavaScript("window.neos75PipStop && window.neos75PipStop()").catch(() => {});
      win.destroy();
    }
    win = null;
    ready = false;
  }

  /** @param {Array<{id: string, name: string, kind: string, is_pip: boolean}>} sources */
  function pickTarget(sources) {
    if (!pipState) return null;
    const mode = pipState.mode || "auto_pip";
    if (mode === "auto_pip") {
      return sources.find(s => s.is_pip) || null;
    }
    if (mode === "window") {
      if (pipState.source_id) {
        const byId = sources.find(s => s.id === pipState.source_id);
        if (byId) return byId;
      }
      if (pipState.source_name) {
        const byName = sources.find(s => s.kind === "window" && s.name === pipState.source_name);
        if (byName) return byName;
      }
      return null;
    }
    if (mode === "screen") {
      if (pipState.source_id) {
        const byId = sources.find(s => s.id === pipState.source_id);
        if (byId) return byId;
      }
      return sources.find(s => s.kind === "screen") || null;
    }
    return null;
  }

  async function scanAndCapture() {
    if (closing || !svc || !pipState || !pipState.want_capture) return;
    let sources = [];
    try {
      sources = await listSources();
    } catch (err) {
      const msg = /denied|permission/i.test(String(err))
        ? "缺少屏幕录制权限，请在系统设置中授权"
        : "无法枚举桌面窗口";
      request(svc.port, "POST", "/api/pip/status", svc.token, { error: msg, stopped: true }).catch(() => {});
      return;
    }
    request(svc.port, "POST", "/api/pip/sources", svc.token, { sources }).catch(() => {});
    const target = pickTarget(sources);
    if (!target) {
      if (win && !win.isDestroyed() && ready) {
        win.webContents.executeJavaScript("window.neos75PipStop && window.neos75PipStop()").catch(() => {});
      }
      request(svc.port, "POST", "/api/pip/status", svc.token, { error: null, stopped: true }).catch(() => {});
      return;
    }
    const w = ensureWindow();
    if (!w || !ready || w.isDestroyed()) return;
    const payload = {
      base: `http://127.0.0.1:${svc.port}`,
      token: svc.token,
      sourceId: target.id,
      sourceName: target.name,
      fit: pipState.fit || "cover",
      fps: Number(pipState.fps || 20),
      quality: Number(pipState.quality || 74),
    };
    w.webContents.executeJavaScript(`window.neos75PipStart && window.neos75PipStart(${JSON.stringify(payload)})`).catch(() => {});
  }

  /**
   * @param {{ port: number, token: string }} serviceInfo
   * @param {any} state
   */
  function sync(serviceInfo, state) {
    svc = serviceInfo;
    pipState = state;
    if (!state || !state.want_capture || !state.enabled) {
      stopCapture();
      return;
    }
    ensureWindow();
    scanAndCapture().catch(() => {});
    if (!scanTimer) {
      scanTimer = setInterval(() => {
        scanAndCapture().catch(() => {});
      }, 2000);
    }
  }

  async function refreshSources(serviceInfo) {
    const sources = await listSources();
    if (serviceInfo) {
      request(serviceInfo.port, "POST", "/api/pip/sources", serviceInfo.token, { sources }).catch(() => {});
    }
    return sources;
  }

  function close() {
    closing = true;
    stopCapture();
  }

  return { sync, refreshSources, close, isPipWindowTitle };
}

module.exports = { createPipCaptureController, isPipWindowTitle };
