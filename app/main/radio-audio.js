// Persistent background audio controller for Neos75 Internet Radio.
// Runs in a hidden BrowserWindow independent of the offscreen widget renderer so
// turning the keyboard knob to another page never interrupts radio playback.
const path = require("path");

/**
 * @param {{ BrowserWindow: typeof Electron.BrowserWindow }} deps
 */
function createRadioAudioController({ BrowserWindow }) {
  /** @type {Electron.BrowserWindow | null} */
  let win = null;
  let ready = false;
  /** @type {{ base: string, token: string, state: any } | null} */
  let pending = null;

  function ensureWindow() {
    if (win && !win.isDestroyed()) return win;
    ready = false;
    win = new BrowserWindow({
      width: 160,
      height: 120,
      show: false,
      webPreferences: {
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        backgroundThrottling: false,
        partition: "neos-radio",
        autoplayPolicy: "no-user-gesture-required",
      },
    });
    win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
    win.webContents.on("will-navigate", e => e.preventDefault());
    win.webContents.setAudioMuted(false);
    win.webContents.on("did-finish-load", () => {
      ready = true;
      if (pending) push(pending);
    });
    win.once("closed", () => {
      win = null;
      ready = false;
    });
    win.loadFile(path.join(__dirname, "radio-host.html")).catch(() => {});
    return win;
  }

  /** @param {{ base: string, token: string, state: any }} payload */
  function push(payload) {
    pending = payload;
    const isPlaying = !!(payload && payload.state && payload.state.playing);
    if (!isPlaying && (!win || win.isDestroyed())) return;
    const target = ensureWindow();
    if (!target || !ready || target.isDestroyed()) return;
    target.webContents
      .executeJavaScript(`window.neos75RadioSync && window.neos75RadioSync(${JSON.stringify(payload)})`)
      .catch(() => {});
  }

  function close() {
    pending = null;
    if (win && !win.isDestroyed()) {
      win.destroy();
    }
    win = null;
    ready = false;
  }

  return { sync: push, close };
}

module.exports = { createRadioAudioController };
