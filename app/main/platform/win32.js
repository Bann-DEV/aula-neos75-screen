"use strict";

const path = require("path");

/** @param {PlatformDeps} deps @returns {PlatformAdapter} */
function createWindowsAdapter({ app, iconImage, execPath, appDir, execFileSync }) {
  const loginOptions = { path: execPath, args: app.isPackaged ? ["--hidden"] : [appDir, "--hidden"] };
  /** @param {{ overlay: string, symbol: string }} colors */
  const overlay = colors => ({ color: colors.overlay, symbolColor: colors.symbol, height: 55 });
  return {
    platformCapabilities: async () => ({ platform: "win32", helperReady: true }),
    openSystemSettings: async () => ({ ok: false, error: "仅 macOS 支持打开系统隐私设置" }),
    requestSystemPermission: async () => ({ ok: false, error: "仅 macOS 支持请求系统隐私授权" }),
    windowChromeOptions: colors => ({ titleBarStyle: "hidden", titleBarOverlay: overlay(colors) }),
    applyTitleBarTheme(win, colors) {
      win.setTitleBarOverlay(overlay(colors));
    },
    bringWindowToFront(win) {
      win.setAlwaysOnTop(true);
      try { win.focus(); } finally { win.setAlwaysOnTop(false); }
    },
    configurePaths() {},
    onActivate() {},
    installApplicationMenu() {},
    trayIcon: () => iconImage(32),
    bindTray: (tray, showWindow) => { tray.on("click", showWindow); },
    adoptDevAutostart(repo) {
      if (!app.isPackaged || !repo) return;
      const key = "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run";
      const name = "electron.app.Electron";
      const out = execFileSync("reg", ["query", key, "/v", name], { encoding: "utf8", windowsHide: true });
      if (!out.toLowerCase().includes(path.join(repo, "app").toLowerCase())) return;
      execFileSync("reg", ["delete", key, "/v", name, "/f"], { windowsHide: true });
      app.setLoginItemSettings({ openAtLogin: true, ...loginOptions });
    },
    setDockVisible() { return null; },
    isDockHidden() { return false; },
    autostartSupported: true,
    loginItemSettings: () => app.getLoginItemSettings(loginOptions),
    setAutostart: enabled => app.setLoginItemSettings({ openAtLogin: enabled, ...loginOptions }),
  };
}

module.exports = { createWindowsAdapter };
