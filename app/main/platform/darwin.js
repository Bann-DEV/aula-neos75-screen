"use strict";

const fs = require("fs");
const path = require("path");

/** @param {PlatformDeps} deps @returns {PlatformAdapter} */
function createDarwinAdapter({ app, Menu, nativeImage, appDir, execFile, shell, systemPreferences }) {
  const privacyPanes = new Map([
    ["accessibility", "Privacy_Accessibility"], ["input_monitoring", "Privacy_ListenEvent"],
    ["audio_capture", "Privacy_AudioCapture"], ["automation", "Privacy_Automation"],
  ]);
  /** @param {{ repo: string, resourcesPath: string, packaged: boolean }} paths */
  const helperBinary = ({ repo, resourcesPath, packaged }) => (
    packaged ? path.join(resourcesPath, "helpers", "Neos75Helper")
      : path.join(repo, "native", "macos", "build", "Neos75Helper")
  );
  /** @param {string} helper @param {string[]} args @param {number} timeout */
  const runHelperJson = (helper, args, timeout = 3000) => new Promise((resolve, reject) => {
    execFile(helper, args, { timeout, encoding: "utf8" }, (error, stdout) => {
      if (error) return reject(error);
      try { resolve(JSON.parse(stdout)); } catch (parseError) { reject(parseError); }
    });
  });
  const DOCK_HIDE_COOLDOWN_MS = 1100;
  let dockDesired = true;
  let dockHidden = false;
  let lastDockHideAt = -Infinity;
  /** @type {NodeJS.Timeout | null} */
  let dockHideTimer = null;
  let dockShowInFlight = false;
  const clearDockHideTimer = () => {
    if (dockHideTimer) {
      clearTimeout(dockHideTimer);
      dockHideTimer = null;
    }
  };
  const scheduleDockHide = () => {
    clearDockHideTimer();
    if (dockDesired) return;
    const doHide = () => {
      dockHideTimer = null;
      if (dockDesired || dockShowInFlight) return;
      lastDockHideAt = Date.now();
      dockHidden = true;
      if (typeof app.dock?.hide === "function") {
        app.dock.hide();
      } else if (typeof app.setActivationPolicy === "function") {
        app.setActivationPolicy("accessory");
      }
    };
    const elapsed = Date.now() - lastDockHideAt;
    if (elapsed >= DOCK_HIDE_COOLDOWN_MS) {
      doHide();
    } else {
      dockHideTimer = setTimeout(doHide, DOCK_HIDE_COOLDOWN_MS - elapsed);
      if (typeof dockHideTimer.unref === "function") dockHideTimer.unref();
    }
  };
  return {
    async platformCapabilities(paths) {
      const helper = helperBinary(paths);
      const hasMainAx = typeof systemPreferences?.isTrustedAccessibilityClient === "function";
      const mainAccessibility = hasMainAx ? Boolean(systemPreferences.isTrustedAccessibilityClient(false)) : undefined;
      try {
        const probe = await runHelperJson(helper, ["capabilities"], 3000);
        if (probe?.platform !== "darwin" || !probe.permissions || !probe.sensors ||
            typeof probe.macos_version !== "string" || typeof probe.arch !== "string" ||
            typeof probe.core_audio_tap_supported !== "boolean" || typeof probe.knob_helper !== "boolean")
          throw new Error("Helper 返回的能力信息不完整");
        return {
          platform: "darwin", helperReady: true, macosVersion: probe.macos_version, arch: probe.arch,
          coreAudioTapSupported: probe.core_audio_tap_supported, knobHelper: probe.knob_helper,
          permissions: probe.permissions, sensors: probe.sensors,
          ...(hasMainAx ? { mainAccessibility } : {}),
        };
      } catch (error) {
        return {
          platform: "darwin", helperReady: false, error: String(error),
          ...(hasMainAx ? { mainAccessibility } : {}),
        };
      }
    },
    async openSystemSettings(pane) {
      const anchor = typeof pane === "string" && privacyPanes.get(pane);
      if (!anchor) return { ok: false, error: "未知的系统隐私设置" };
      try {
        await shell.openExternal("x-apple.systempreferences:com.apple.preference.security?" + anchor);
        return { ok: true };
      } catch (error) { return { ok: false, error: String(error) }; }
    },
    async requestSystemPermission(pane, paths) {
      const anchor = typeof pane === "string" && privacyPanes.get(pane);
      if (!anchor) return { ok: false, error: "未知的系统隐私设置" };
      let granted = false;
      if (pane === "accessibility" && typeof systemPreferences?.isTrustedAccessibilityClient === "function") {
        // Trigger macOS's native Accessibility prompt from the enclosing .app so Neos75Screen.app
        // is registered in System Settings automatically without manual drag-and-drop.
        granted = Boolean(systemPreferences.isTrustedAccessibilityClient(true));
      }
      if (paths && typeof execFile === "function") {
        try {
          const helper = helperBinary(paths);
          const reply = await runHelperJson(helper, ["request-permission", pane], 5000);
          granted = reply?.granted === true && (pane !== "accessibility" || granted);
        } catch { granted = false; }
      }
      if (!granted) {
        try {
          await shell.openExternal("x-apple.systempreferences:com.apple.preference.security?" + anchor);
        } catch (error) {
          return { ok: false, error: String(error) };
        }
      }
      return { ok: true, granted, openedSettings: !granted };
    },
    windowChromeOptions: () => ({ titleBarStyle: "hiddenInset", trafficLightPosition: { x: 14, y: 20 } }),
    applyTitleBarTheme() {},
    bringWindowToFront(win) {
      app.focus({ steal: true });
      win.focus();
    },
    configurePaths(dataDir, homeOverride) {
      const cache = homeOverride || path.join(app.getPath("home"), "Library", "Caches", "neos75screen");
      const session = path.join(cache, "electron");
      fs.mkdirSync(dataDir, { recursive: true });
      fs.mkdirSync(session, { recursive: true });
      app.setPath("userData", dataDir);
      app.setPath("sessionData", session);
    },
    onActivate: showWindow => { app.on("activate", showWindow); },
    installApplicationMenu() {
      Menu.setApplicationMenu(Menu.buildFromTemplate([
        { label: "Neos75 屏幕", submenu: [
          { role: "about", label: "关于 Neos75 屏幕" },
          { type: "separator" },
          { role: "hide", label: "隐藏 Neos75 屏幕" },
          { role: "quit", label: "退出 Neos75 屏幕", accelerator: "Cmd+Q" },
        ] },
        { label: "编辑", submenu: [
          { role: "undo", label: "撤销", accelerator: "Cmd+Z" },
          { role: "redo", label: "重做", accelerator: "Cmd+Shift+Z" },
          { type: "separator" },
          { role: "cut", label: "剪切", accelerator: "Cmd+X" },
          { role: "copy", label: "复制", accelerator: "Cmd+C" },
          { role: "paste", label: "粘贴", accelerator: "Cmd+V" },
          { role: "selectAll", label: "全选", accelerator: "Cmd+A" },
        ] },
        { role: "windowMenu", label: "窗口", submenu: [
          { role: "minimize", label: "最小化", accelerator: "Cmd+M" },
          { role: "close", label: "关闭窗口", accelerator: "Cmd+W" },
        ] },
      ]));
    },
    trayIcon() {
      // Extract the bright ring from its dark backing. Supply a 2x bitmap for an 18-point tray icon.
      const image = nativeImage.createFromPath(path.join(appDir, "assets", "ring.png"));
      const size = 36;
      const pixels = image.resize({ width: size, height: size, quality: "best" }).toBitmap();
      for (let i = 0; i < pixels.length; i += 4) {
        const alpha = Math.min(pixels[i + 3], Math.max(0, (pixels[i + 1] - 24) * 8));
        pixels.fill(0, i, i + 3);
        pixels[i + 3] = alpha;
      }
      const img = nativeImage.createFromBitmap(pixels, { width: size, height: size, scaleFactor: 2 });
      img.setTemplateImage(true);
      return img;
    },
    bindTray() {},
    adoptDevAutostart() {},
    setDockVisible(visible) {
      if (!visible) {
        dockDesired = false;
        if (dockShowInFlight) return null;
        const stillVisible = typeof app.dock?.isVisible === "function" ? app.dock.isVisible() : !dockHidden;
        if (dockHidden && !stillVisible && !dockHideTimer) return null;
        scheduleDockHide();
        return null;
      }
      dockDesired = true;
      clearDockHideTimer();
      const alreadyVisible = typeof app.dock?.isVisible === "function" ? app.dock.isVisible() : !dockHidden;
      if (!dockHidden && !dockShowInFlight && alreadyVisible) return null;
      dockHidden = false;
      if (typeof app.dock?.show === "function") {
        dockShowInFlight = true;
        return Promise.resolve(app.dock.show()).catch(() => {}).finally(() => {
          dockShowInFlight = false;
          if (!dockDesired) scheduleDockHide();
        });
      }
      if (typeof app.setActivationPolicy === "function") {
        app.setActivationPolicy("regular");
      }
      return null;
    },
    isDockHidden() {
      return dockHidden || !dockDesired;
    },
    autostartSupported: app.isPackaged,
    loginItemSettings: () => app.getLoginItemSettings(),
    setAutostart(enabled) {
      if (app.isPackaged) app.setLoginItemSettings({ openAtLogin: enabled });
    },
  };
}

module.exports = { createDarwinAdapter };
