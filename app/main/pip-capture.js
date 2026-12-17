// The native source list stays in the desktop process. Only explicit choices can arm capture.
const path = require("path");

function isPipWindowTitle(name) {
  return /^(?:picture[\s-]?in[\s-]?picture|画中画|小窗播放|浮动视频|pip\s*window)$/i.test(name.trim());
}

function pickTarget(sources, state) {
  if (state.mode === "auto_pip") return sources.find(s => s.kind === "window" && s.is_pip);
  return sources.find(s => s.kind === state.mode && s.id === state.source_id && s.name === state.source_name);
}

/** @param {{BrowserWindow: typeof Electron.BrowserWindow, desktopCapturer: typeof Electron.desktopCapturer, request: Function}} deps */
function createPipCaptureController({ BrowserWindow, desktopCapturer, request }) {
  /** @type {Electron.BrowserWindow | null} */
  let win = null;
  /** @type {NodeJS.Timeout | undefined} */
  let timer;
  let generation = 0;
  let active = "";

  async function refreshSources() {
    const raw = await desktopCapturer.getSources({
      types: ["window", "screen"], thumbnailSize: { width: 0, height: 0 }, fetchWindowIcons: false,
    });
    return raw.filter(s => s.id && s.name && !/Neos75 (PiP|Radio) /i.test(s.name)).map(s => ({
      id: s.id, name: s.name.slice(0, 160), kind: s.id.startsWith("screen:") ? "screen" : "window",
      is_pip: s.id.startsWith("window:") && isPipWindowTitle(s.name),
    }));
  }

  function close() {
    generation++;
    active = "";
    clearTimeout(timer);
    if (win && !win.isDestroyed()) win.destroy();
    win = null;
  }

  function sync(svc, state) {
    if (!state?.enabled || !state.want_capture || !state.capture_id) return close();
    if (active === state.capture_id) return;
    close();
    active = state.capture_id;
    const current = generation;
    const status = error => request(svc.port, "POST", "/api/pip/status", svc.token, {
      capture_id: state.capture_id, error, lost: true,
    }).catch(() => {});

    async function start() {
      try {
        const target = pickTarget(await refreshSources(), state);
        if (current !== generation) return;
        if (!target) {
          if (state.mode === "auto_pip") timer = setTimeout(start, 2000);
          else status("来源已关闭或已变更，请重新选择");
          return;
        }
        const host = win = new BrowserWindow({
          width: 480, height: 360, show: false,
          webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false,
            partition: "neos-pip", backgroundThrottling: false },
        });
        host.webContents.setAudioMuted(true);
        host.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
        host.webContents.on("will-navigate", e => e.preventDefault());
        await host.loadFile(path.join(__dirname, "pip-host.html"));
        if (current !== generation) return;
        const payload = {
          base: "http://127.0.0.1:" + svc.port, token: svc.token, captureId: state.capture_id,
          sourceId: target.id, fit: state.fit, fps: state.fps,
        };
        // Resolves only when the track ends. A stale completion must never restart capture.
        const reason = await host.webContents.executeJavaScript(
          "window.neos75PipStart(" + JSON.stringify(payload) + ")", true);
        if (current !== generation) return;
        host.destroy();
        win = null;
        if (!reason && state.mode === "auto_pip") {
          status(null);
          timer = setTimeout(start, 2000);
        } else status(reason || "投屏来源已关闭，请重新选择");
      } catch {
        if (current !== generation) return;
        close();
        status("无法采集，请检查屏幕录制权限并重新选择");
      }
    }
    void start();
  }

  return { sync, refreshSources, close };
}
module.exports = { createPipCaptureController, isPipWindowTitle, pickTarget };
