"use strict";

const fs = require("fs");
const path = require("path");

/** @type {Set<PrivacyPane>} */
const VALID_PANES = new Set(["accessibility", "input_monitoring", "audio_capture", "automation"]);

/**
 * Resolve the macOS .app bundle path suitable for native Finder drag-and-drop into System Settings.
 * @param {string} execPath
 * @param {boolean} isPackaged
 * @param {(p: string) => boolean} [existsSync]
 * @returns {string | null}
 */
function resolveAppBundlePath(execPath, isPackaged, existsSync = fs.existsSync) {
  if (isPackaged && typeof execPath === "string" && execPath) {
    const candidate = path.resolve(execPath, "..", "..", "..");
    if (candidate.endsWith(".app") && existsSync(candidate)) return candidate;
  }
  const installed = "/Applications/Neos75Screen.app";
  if (existsSync(installed)) return installed;
  return null;
}

/**
 * @param {PrivacyPane} pane
 * @param {PlatformCapabilities | null} probe
 * @returns {boolean}
 */
function isPaneGranted(pane, probe) {
  if (!probe || !probe.permissions) return false;
  return probe.permissions[pane] === true && (pane !== "accessibility" || probe.mainAccessibility !== false);
}

/**
 * Create the macOS always-on-top floating permission companion window controller.
 * @param {{
 *   BrowserWindow: typeof Electron.BrowserWindow,
 *   ipcMain: Electron.IpcMain,
 *   screen: Electron.Screen,
 *   app: Electron.App,
 *   nativeImage: typeof Electron.NativeImage,
 *   shell: Pick<Electron.Shell, "showItemInFolder">,
 *   platform: PlatformAdapter,
 *   appDir: string,
 *   execPath: string,
 *   getPaths: () => { repo: string, resourcesPath: string, packaged: boolean },
 *   getTheme: () => { id: ThemeId, uiStyle: UIStyle, bg: string },
 *   onPermissionsUpdated?: (probe: PlatformCapabilities) => void,
 *   onGranted?: (pane: PrivacyPane) => void,
 *   systemMediaStatus?: () => Promise<SystemMediaStatus | null>,
 *   installSystemMedia?: () => Promise<{ installed?: boolean, error?: string }>,
 * }} deps
 */
function createMacGuideController(deps) {
  const {
    BrowserWindow, ipcMain, screen, app, nativeImage, shell, platform,
    appDir, execPath, getPaths, getTheme, onPermissionsUpdated, onGranted,
    systemMediaStatus, installSystemMedia,
  } = deps;

  /** @type {Electron.BrowserWindow | null} */
  let guideWin = null;
  /** @type {PrivacyPane} */
  let activePane = "accessibility";
  /** @type {PlatformCapabilities | null} */
  let lastProbe = null;
  /** @type {string} */
  let lastProbeKey = "";
  /** @type {NodeJS.Timeout | null} */
  let pollTimer = null;
  /** @type {NodeJS.Timeout | null} */
  let autoCloseTimer = null;
  /** @type {NodeJS.Timeout | null} */
  let dragHintTimer = null;
  let polling = false;
  let generation = 0;
  let dragged = false;
  let dragCheckReady = false;
  let staleAfterDrag = false;
  /** @type {string | null} */
  let bundlePath = null;
  /** @type {Electron.NativeImage | null} */
  let dragIcon = null;
  /** @type {SystemMediaStatus | null} */
  let lastSystemMedia = null;

  /** @param {Electron.IpcMainEvent | Electron.IpcMainInvokeEvent} event */
  function isGuideSender(event) {
    if (!guideWin || guideWin.isDestroyed()) return false;
    if (event.sender !== guideWin.webContents) return false;
    if ("senderFrame" in event && event.senderFrame && event.senderFrame !== guideWin.webContents.mainFrame) {
      return false;
    }
    return true;
  }

  function buildState() {
    const theme = getTheme();
    const granted = isPaneGranted(activePane, lastProbe);
    const mismatch = activePane === "accessibility"
      && lastProbe?.mainAccessibility === true
      && lastProbe?.permissions?.accessibility === false;
    return {
      pane: activePane,
      theme: theme.id,
      uiStyle: theme.uiStyle,
      appName: "Neos75 屏幕",
      bundlePath,
      canDrag: Boolean(bundlePath && dragIcon && !dragIcon.isEmpty()),
      granted,
      mismatch,
      staleAfterDrag: !granted && !mismatch && staleAfterDrag,
      probe: lastProbe,
      systemMedia: lastSystemMedia,
    };
  }

  function pushState() {
    if (!guideWin || guideWin.isDestroyed()) return;
    try { guideWin.webContents.send("mac-guide:state", buildState()); } catch { /* window closing */ }
  }

  function stopTimers() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (autoCloseTimer) { clearTimeout(autoCloseTimer); autoCloseTimer = null; }
    if (dragHintTimer) { clearTimeout(dragHintTimer); dragHintTimer = null; }
  }

  function resetDragState() {
    dragged = false;
    dragCheckReady = false;
    staleAfterDrag = false;
    if (dragHintTimer) { clearTimeout(dragHintTimer); dragHintTimer = null; }
  }

  function close() {
    generation++;
    stopTimers();
    resetDragState();
    const win = guideWin;
    guideWin = null;
    if (win && !win.isDestroyed()) win.close();
  }

  function positionGuide(win) {
    try {
      const display = screen.getDisplayNearestPoint(screen.getCursorScreenPoint());
      const { x, y, width, height } = display.workArea;
      const [w, h] = win.getSize();
      const targetX = Math.max(x + 16, x + width - w - 24);
      const targetY = y + Math.max(24, Math.min(92, Math.round((height - h) * 0.2)));
      win.setPosition(targetX, targetY, false);
    } catch { /* keep default placement */ }
  }

  async function pollOnce() {
    if (polling || !guideWin || guideWin.isDestroyed()) return;
    const current = generation;
    polling = true;
    try {
      const probe = await platform.platformCapabilities(getPaths());
      if (current !== generation) return;
      lastProbe = probe;
      const key = JSON.stringify([probe.helperReady, probe.mainAccessibility, probe.permissions]);
      if (key !== lastProbeKey) {
        lastProbeKey = key;
        onPermissionsUpdated?.(probe);
      }
      if (isPaneGranted(activePane, probe)) {
        resetDragState();
        pushState();
        stopTimers();
        onGranted?.(activePane);
        autoCloseTimer = setTimeout(() => { close(); }, 1800);
      } else {
        if (dragged && dragCheckReady && !staleAfterDrag) {
          staleAfterDrag = true;
        }
        pushState();
      }
    } catch { /* ignore transient probe errors */ }
    finally { polling = false; }
  }

  function startPolling() {
    stopTimers();
    // Only these two TCC states are observable with the prompt-free capabilities probe.
    if (activePane === "accessibility" || activePane === "input_monitoring") {
      pollTimer = setInterval(() => { void pollOnce(); }, 1200);
    }
  }

  ipcMain.handle("mac-guide:state", async event => {
    if (!isGuideSender(event)) return null;
    return buildState();
  });

  ipcMain.on("mac-guide:start-drag", event => {
    if (!isGuideSender(event)) return;
    if (!bundlePath || !dragIcon || dragIcon.isEmpty() || !fs.existsSync(bundlePath)) return;
    try {
      event.sender.startDrag({ file: bundlePath, icon: dragIcon });
    } catch { /* ignore drag cancellation */ }
    if (activePane === "accessibility" || activePane === "input_monitoring") {
      const dragGen = generation;
      dragged = true;
      dragCheckReady = false;
      staleAfterDrag = false;
      if (dragHintTimer) clearTimeout(dragHintTimer);
      pushState();
      // After dragging an ad-hoc updated app onto an existing TCC entry, macOS keeps the old
      // cdhash unless the user removes the stale row with "-" first. Surface a clear hint if
      // probing still reports unauthorized shortly after the drag.
      dragHintTimer = setTimeout(() => {
        dragHintTimer = null;
        if (dragGen !== generation || !guideWin || guideWin.isDestroyed()) return;
        dragCheckReady = true;
        if (!polling) void pollOnce();
      }, 2600);
    }
  });

  ipcMain.handle("mac-guide:open-settings", async (event, pane) => {
    if (!isGuideSender(event)) return { ok: false, error: "未授权的调用来源" };
    const target = VALID_PANES.has(pane) ? pane : activePane;
    return platform.openSystemSettings(target);
  });

  ipcMain.handle("mac-guide:reveal-app", async event => {
    if (!isGuideSender(event)) return { ok: false, error: "未授权的调用来源" };
    if (!bundlePath) return { ok: false, error: "未找到安装后的应用文件" };
    shell.showItemInFolder(bundlePath);
    return { ok: true };
  });

  ipcMain.handle("mac-guide:enable-system-media", async event => {
    if (!isGuideSender(event)) return { ok: false, error: "未授权的调用来源" };
    if (!installSystemMedia) return { ok: false, error: "当前版本不支持系统媒体信息" };
    try {
      const status = await installSystemMedia();
      if (!status || status.installed !== true) {
        return { ok: false, error: status?.error || "未能启用系统媒体信息" };
      }
      lastSystemMedia = /** @type {SystemMediaStatus} */ (status);
      pushState();
      return { ok: true, status };
    } catch (error) {
      return { ok: false, error: error instanceof Error ? error.message : String(error) };
    }
  });

  ipcMain.handle("mac-guide:relaunch", async event => {
    if (!isGuideSender(event)) return { ok: false, error: "未授权的调用来源" };
    app.relaunch();
    app.quit();
    return { ok: true };
  });

  ipcMain.handle("mac-guide:close", async event => {
    if (!isGuideSender(event)) return { ok: false, error: "未授权的调用来源" };
    close();
    return { ok: true };
  });

  return {
    /**
     * Trigger macOS permission registration/settings and show the always-on-top companion guide.
     * @param {unknown} pane
     */
    async open(pane) {
      if (typeof pane !== "string" || !VALID_PANES.has(/** @type {PrivacyPane} */ (pane))) {
        return { ok: false, error: "未知的系统隐私设置" };
      }
      const targetPane = /** @type {PrivacyPane} */ (pane);
      const current = ++generation;
      stopTimers();
      resetDragState();

      const req = await platform.requestSystemPermission(targetPane, getPaths());
      if (current !== generation) return { ok: true, guideOpened: false };
      if (!req.ok) {
        if (guideWin) startPolling();
        return req;
      }

      const probe = await platform.platformCapabilities(getPaths()).catch(() => null);
      if (current !== generation) return { ok: true, guideOpened: false };
      activePane = targetPane;
      lastProbe = probe;
      lastSystemMedia = await systemMediaStatus?.().catch(() => null) ?? null;
      if (current !== generation) return { ok: true, guideOpened: false };
      if (probe) {
        lastProbeKey = JSON.stringify([probe.helperReady, probe.mainAccessibility, probe.permissions]);
        onPermissionsUpdated?.(probe);
      }

      if (req.granted || isPaneGranted(targetPane, lastProbe)) {
        if (guideWin && !guideWin.isDestroyed()) close();
        return { ok: true, granted: true, openedSettings: false, guideOpened: false };
      }

      bundlePath = resolveAppBundlePath(execPath, app.isPackaged);
      if (!dragIcon) {
        // ring.png is the source of our app icon. getFileIcon's large size traps on macOS.
        const image = nativeImage.createFromPath(path.join(appDir, "assets", "ring.png"));
        if (!image.isEmpty()) dragIcon = image.resize({ width: 56, height: 56, quality: "best" });
      }
      const theme = getTheme();
      if (!guideWin || guideWin.isDestroyed()) {
        const win = new BrowserWindow({
          width: 356,
          height: 592,
          resizable: false,
          maximizable: false,
          minimizable: false,
          fullscreenable: false,
          frame: false,
          alwaysOnTop: true,
          hasShadow: true,
          roundedCorners: true,
          skipTaskbar: true,
          show: false,
          backgroundColor: theme.bg,
          webPreferences: {
            preload: path.join(appDir, "preload-guide.js"),
            contextIsolation: true,
            nodeIntegration: false,
            sandbox: true,
          },
        });
        guideWin = win;
        win.setAlwaysOnTop(true, "floating");
        const skipTransform = Boolean(platform.isDockHidden?.());
        try {
          win.setVisibleOnAllWorkspaces(true, skipTransform
            ? { visibleOnFullScreen: true, skipTransformProcessType: true }
            : { visibleOnFullScreen: true });
        } catch { /* ignore */ }
        positionGuide(win);
        win.on("closed", () => {
          if (guideWin === win) {
            generation++;
            stopTimers();
            guideWin = null;
          }
        });
        win.once("ready-to-show", () => {
          if (guideWin === win) {
            win.showInactive();
            pushState();
          }
        });
        try {
          await win.loadFile(path.join(appDir, "renderer", "mac-guide.html"));
        } catch (error) {
          if (current === generation) {
            close();
            return { ok: false, error: String(error) };
          }
        }
        if (current !== generation) return { ok: true, guideOpened: false };
      } else {
        try { guideWin.setBackgroundColor(theme.bg); } catch { /* ignore */ }
        if (!guideWin.isVisible()) guideWin.showInactive();
        pushState();
      }
      startPolling();
      return { ok: true, granted: false, openedSettings: true, guideOpened: true };
    },

    /** @param {{ id: ThemeId, bg: string }} theme */
    syncTheme(theme) {
      if (!guideWin || guideWin.isDestroyed()) return;
      try { guideWin.setBackgroundColor(theme.bg); } catch { /* ignore */ }
      pushState();
    },

    close,
  };
}

module.exports = { createMacGuideController, resolveAppBundlePath, isPaneGranted };
