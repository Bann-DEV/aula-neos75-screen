// Private loopback HTTP interface for neos75d. Widget windows never receive IPC or bridge credentials.
const http = require("node:http");
const { randomBytes, randomUUID, timingSafeEqual } = require("node:crypto");

const partition = "neos75-widget-render";
const capabilities = { bgra: true, png: true, cdp: true, events: true };
// This is the offscreen compositor's clock. The SDK still paces actual screen updates.
const LIVE_PAINT_HZ = 240;
const LIVE_GAP_MS = 180;
const PAINT_WAIT_TIMEOUT_MS = 2000;
const SCREENSHOT_TIMEOUT_MS = 8000;

// Only the authenticated service can subscribe. No key or mouse data leaves the OS.
function sessionEvents(res, idle, monitor) {
  /** @type {boolean | null} */
  let locked = null;
  let lastIdle = -1;
  let lastSent = 0;
  res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
  function send(force = false) {
    if (locked === null) {
      const state = monitor.getSystemIdleState(1);
      if (state !== "unknown") {
        locked = state === "locked";
        force = true;
      }
    }
    const seconds = idle ? monitor.getSystemIdleTime() : 0;
    const now = Date.now();
    if (idle && !force && seconds === lastIdle && now - lastSent < 3000) return;
    lastIdle = seconds;
    lastSent = now;
    res.write("data: " + JSON.stringify({ locked, seconds }) + "\n\n");
  }
  const lock = () => { locked = true; send(true); };
  const unlock = () => { locked = false; send(true); };
  monitor.on("lock-screen", lock);
  monitor.on("unlock-screen", unlock);
  const timer = setInterval(send, idle ? 250 : 3000);
  res.once("close", () => {
    clearInterval(timer);
    monitor.removeListener("lock-screen", lock);
    monitor.removeListener("unlock-screen", unlock);
  });
  send(true);
}

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

/** @param {string} value */
function allowedNavigation(value) {
  if (value === "about:blank") return true;
  try {
    const url = new URL(value);
    return url.protocol === "file:" ||
      (url.protocol === "http:" && url.hostname === "127.0.0.1" && !!url.port && !url.username && !url.password);
  } catch {
    return false;
  }
}

/** @param {Electron.Session} session */
function isolateSession(session, bridgeOrigin) {
  session.setPermissionRequestHandler((_contents, _permission, answer) => answer(false));
  session.setPermissionCheckHandler(() => false);
  session.setDevicePermissionHandler(() => false);
  session.setDisplayMediaRequestHandler((_request, answer) => answer({}));
  session.on("will-download", event => event.preventDefault());
  session.webRequest.onBeforeRequest((details, answer) => {
    const url = new URL(details.url);
    let cancel = url.origin === bridgeOrigin || (details.resourceType === "mainFrame" && !allowedNavigation(details.url));
    if (url.protocol === "file:") {
      try { cancel ||= /\/service\.json$/i.test(decodeURIComponent(url.pathname)); }
      catch { cancel = true; }
    }
    answer({ cancel });
  });
}

/**
 * Reduce a captured Retina representation to exactly the requested number of physical pixels.
 * @param {Electron.NativeImage} image
 * @param {number} width
 * @param {number} height
 * @param {"bgra" | "png"} format
 * @param {typeof Electron.nativeImage} nativeImage
 */
function captureBytes(image, width, height, format, nativeImage) {
  const [scaleFactor = 1] = image.getScaleFactors();
  const size = image.getSize(scaleFactor);
  const bitmap = image.toBitmap({ scaleFactor });
  // Electron versions report either DIP or representation dimensions. Validate against the actual pixels.
  let w = size.width, h = size.height;
  if (w * h * 4 !== bitmap.length) {
    w = Math.round(w * scaleFactor);
    h = Math.round(h * scaleFactor);
  }
  if (!w || !h || w * h * 4 !== bitmap.length) throw new Error("截图像素尺寸无效");
  if (w === width && h === height) return format === "bgra" ? bitmap : image.toPNG({ scaleFactor });
  const physical = nativeImage.createFromBitmap(bitmap, { width: w, height: h, scaleFactor: 1 });
  const resized = physical.resize({ width, height });
  return format === "bgra" ? resized.toBitmap() : resized.toPNG();
}

/** @param {Electron.WebContents} contents */
async function navigate(contents, { url, timeout = 20, allow_pending = false }) {
  if (!allowedNavigation(url)) throw new HttpError(403, "页面地址不允许");
  if (!Number.isFinite(timeout) || timeout <= 0) throw new HttpError(400, "导航超时值无效");
  const expired = Symbol("load timeout");
  let committed = false, timer;
  const onCommit = () => { committed = true; };
  contents.once("did-navigate", onCommit);
  try {
    await Promise.race([
      contents.loadURL(url),
      new Promise((_resolve, reject) => { timer = setTimeout(() => reject(expired), timeout * 1000); }),
    ]);
  } catch (error) {
    if (error !== expired) throw error;
    if (allow_pending && committed) {
      // executeJavaScript waits for the load event. CDP can inspect a parsed page with pending resources.
      const state = await contents.debugger.sendCommand("Runtime.evaluate", {
        expression: "document.readyState !== 'loading' && !!document.body", returnByValue: true,
      });
      if (state.result.value === true) return;
    }
    throw new HttpError(408, "页面加载超时");
  } finally {
    contents.off("did-navigate", onCommit);
    clearTimeout(timer);
  }
}

/** @param {http.IncomingMessage} req */
async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 16 * 1024 * 1024) throw new HttpError(413, "请求过大");
    chunks.push(chunk);
  }
  try {
    const body = JSON.parse(Buffer.concat(chunks).toString());
    if (body && typeof body === "object" && !Array.isArray(body)) return body;
  } catch { /* malformed request */ }
  throw new HttpError(400, "无效的 JSON 对象");
}

/**
 * @param {{BrowserWindow: typeof Electron.BrowserWindow, nativeImage: typeof Electron.nativeImage,
 *          createServer?: typeof http.createServer}} deps
 * @returns {Promise<RenderBridge>}
 */
async function startRenderBridge({ BrowserWindow, nativeImage, createServer = http.createServer }) {
  const token = randomBytes(32).toString("hex");
  const expected = Buffer.from(token);
  const pages = new Map();
  const sessions = new WeakSet();
  let host = "";
  let closing = false;

  let generation = 0;
  function clearPages() {
    generation++;
    for (const { win } of pages.values()) win.destroy();
  }

  async function createPage({ width = 480, height = 360, scale = 1 }) {
    if (![width, height].every(n => Number.isInteger(n) && n > 0 && n <= 4096) ||
        !Number.isFinite(scale) || scale <= 0 || scale > 4) throw new HttpError(400, "页面尺寸无效");
    const win = new BrowserWindow({
      width, height, show: false, useContentSize: true,
      webPreferences: { offscreen: true, sandbox: true, contextIsolation: true, nodeIntegration: false,
        backgroundThrottling: false, webSecurity: true, partition },
    });
    const wc = win.webContents;
    const id = randomUUID();
    /** @type {Set<http.ServerResponse>} */
    const streams = new Set();
    const normalHz = wc.getFrameRate();
    let lastCapture;
    let restore;
    function liveCapture() {
      const now = performance.now();
      // Boost the first paint and sustained activity. A single background preview
      // or the 4 Hz idle poll should not leave all the hidden tabs running fast.
      const active = lastCapture === undefined || now - lastCapture < LIVE_GAP_MS;
      lastCapture = now;
      if (!active || normalHz >= LIVE_PAINT_HZ) return;
      if (!restore) wc.setFrameRate(LIVE_PAINT_HZ);
      clearTimeout(restore);
      restore = setTimeout(() => {
        restore = undefined;
        if (!win.isDestroyed()) wc.setFrameRate(normalHz);
      }, LIVE_GAP_MS);
    }
    /** @type {Set<(error: Error) => void>} */
    const aborts = new Set();
    /** @param {Error} error */
    function failPending(error) {
      for (const abort of aborts) abort(error);
      aborts.clear();
    }
    /**
     * @template T
     * @param {Promise<T>} work
     * @param {number} [timeoutMs]
     * @param {string} [timeoutMessage]
     * @returns {Promise<T>}
     */
    async function guard(work, timeoutMs, timeoutMessage) {
      if (page.crashed || win.isDestroyed()) throw new HttpError(500, "渲染页面已失效");
      /** @type {((error: Error) => void) | undefined} */
      let onAbort;
      /** @type {ReturnType<typeof setTimeout> | undefined} */
      let timer;
      try {
        const racers = [
          work,
          new Promise((_resolve, reject) => {
            onAbort = reject;
            aborts.add(reject);
          }),
        ];
        if (timeoutMs && timeoutMs > 0) {
          racers.push(new Promise((_resolve, reject) => {
            timer = setTimeout(() => reject(new HttpError(504, timeoutMessage || "渲染操作超时")), timeoutMs);
          }));
        }
        return await Promise.race(racers);
      } finally {
        if (onAbort) aborts.delete(onAbort);
        clearTimeout(timer);
      }
    }
    const page = { win, streams, width, height, liveCapture, crashed: false, guard };
    pages.set(id, page);
    win.once("closed", () => {
      clearTimeout(restore);
      failPending(new HttpError(404, "渲染页面已关闭"));
      for (const stream of streams) stream.end();
      streams.clear();
      pages.delete(id);
    });
    function emit(method, params) {
      const event = "data: " + JSON.stringify({ method, params }) + "\n\n";
      for (const stream of streams) stream.write(event);
    }
    try {
      if (!sessions.has(wc.session)) {
        isolateSession(wc.session, "http://" + host);
        sessions.add(wc.session);
      }
      wc.setAudioMuted(true);
      wc.setWindowOpenHandler(() => ({ action: "deny" }));
      wc.on("will-navigate", event => { if (!allowedNavigation(event.url)) event.preventDefault(); });
      wc.on("will-redirect", event => { if (event.isMainFrame && !allowedNavigation(event.url)) event.preventDefault(); });
      wc.on("render-process-gone", (_event, details) => {
        page.crashed = true;
        emit("Inspector.targetCrashed", details);
        pages.delete(id);
        failPending(new HttpError(500, `渲染进程已崩溃 (${details?.reason || "unknown"})`));
        if (!win.isDestroyed()) win.destroy();
      });
      const debug = wc.debugger;
      debug.on("message", (_event, method, params) => emit(method, params));
      debug.attach("1.3");
      await wc.loadURL("about:blank");
      await debug.sendCommand("Page.enable");
      await debug.sendCommand("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: scale, mobile: false });
      await debug.sendCommand("Emulation.setFocusEmulationEnabled", { enabled: true });
      return { id };
    } catch (error) {
      if (!win.isDestroyed()) win.destroy();
      throw error;
    }
  }

  /** @param {http.IncomingMessage} req @param {http.ServerResponse} res */
  async function handle(req, res) {
    if (!host || req.headers.host !== host) throw new HttpError(403, "Host 无效");
    const supplied = Buffer.from(String(req.headers["x-neos75-render-token"] || ""));
    if (supplied.length !== expected.length || !timingSafeEqual(supplied, expected)) throw new HttpError(401, "未授权");
    const url = new URL(req.url || "/", "http://" + host);
    const started = generation;
    const body = req.method === "POST" ? await readBody(req) : {};
    if (closing) throw new HttpError(503, "渲染服务正在关闭");
    if (req.method === "GET" && url.pathname === "/health") return { ok: true, capabilities };
    if (req.method === "GET" && url.pathname === "/session") {
      sessionEvents(res, url.searchParams.get("idle") === "1", require("electron").powerMonitor);
      return;
    }
    if (req.method === "DELETE" && url.pathname === "/pages") {
      clearPages();
      return { ok: true };
    }
    if (req.method === "POST" && url.pathname === "/pages") {
      if (started !== generation) throw new HttpError(409, "渲染服务已切换");
      const result = await createPage(body);
      if (res.destroyed) pages.get(result.id)?.win.destroy();
      return result;
    }
    const match = /^\/pages\/([^/]+)(?:\/(\w+))?$/.exec(url.pathname);
    const page = match && pages.get(match[1]);
    if (!match || !page) throw new HttpError(404, "渲染页面不存在");
    const wc = page.win.webContents;
    switch (req.method + " " + (match[2] || "")) {
      case "DELETE ":
        pages.delete(match[1]);
        for (const stream of page.streams) stream.end();
        page.streams.clear();
        try {
          if (!wc.isDestroyed?.() && wc.debugger?.isAttached?.()) wc.debugger.detach();
        } catch { /* already detached */ }
        if (!page.win.isDestroyed?.()) page.win.destroy();
        return { ok: true };
      case "POST goto":
        await navigate(wc, body);
        return { ok: true };
      case "POST evaluate": {
        const arg = body.arg == null ? "" : JSON.stringify(body.arg);
        const timeoutMs = (body.timeout ?? 30) * 1000;
        const result = await page.guard(
          wc.debugger.sendCommand("Runtime.evaluate", {
            expression: "(" + body.function + ")(" + arg + ")", returnByValue: true, awaitPromise: true,
            timeout: timeoutMs,
          }),
          timeoutMs + 1000,
          "页面脚本执行超时",
        );
        if (result.exceptionDetails) {
          throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
        }
        return result.result.value ?? null;
      }
      case "POST cdp":
        if (body.method === "Page.navigate" && !allowedNavigation(body.params?.url)) throw new HttpError(403, "页面地址不允许");
        return wc.debugger.sendCommand(body.method, body.params || {});
      case "GET events":
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
        res.write(": connected\n\n");
        page.streams.add(res);
        res.once("close", () => page.streams.delete(res));
        return;
      case "GET screenshot": {
        const format = url.searchParams.get("format");
        if (format !== "png" && format !== "bgra") throw new HttpError(400, "截图格式无效");
        // The live runner requests BGRA immediately after changing the DOM. The first animation
        // callback still runs before paint. Give Chromium a paint opportunity before capturePage,
        // with a bounded wait if a widget stops receiving animation callbacks.
        if (format === "bgra") {
          page.liveCapture();
          await page.guard(
            wc.debugger.sendCommand("Runtime.evaluate", {
              expression: `new Promise(resolve => {
                const timer = setTimeout(resolve, 20);
                requestAnimationFrame(() => requestAnimationFrame(() => {
                  clearTimeout(timer);
                  resolve();
                }));
              })`,
              awaitPromise: true,
              timeout: PAINT_WAIT_TIMEOUT_MS,
            }),
            PAINT_WAIT_TIMEOUT_MS,
            "等待页面绘制超时",
          );
        }
        // On fractional desktop scaling the hidden window can have a few extra
        // pixels on its right/bottom edges. Capture only the emulated viewport.
        const viewport = { x: 0, y: 0, width: page.width, height: page.height };
        const image = await page.guard(
          wc.capturePage(viewport, { stayHidden: true }),
          SCREENSHOT_TIMEOUT_MS,
          "页面截图超时",
        );
        const bytes = captureBytes(image, page.width, page.height, format, nativeImage);
        res.writeHead(200, { "Content-Type": format === "png" ? "image/png" : "application/octet-stream",
          "Content-Length": bytes.length });
        res.end(bytes);
        return;
      }
      default:
        throw new HttpError(404, "未知渲染操作");
    }
  }

  const server = createServer(async (req, res) => {
    try {
      const result = await handle(req, res);
      if (res.headersSent) return;
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(result ?? null));
    } catch (error) {
      if (!res.headersSent) res.writeHead(error instanceof HttpError ? error.status : 500, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: error instanceof Error ? error.message : String(error) }));
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => { server.off("error", reject); resolve(undefined); });
  });
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("无法获取渲染端口");
  host = "127.0.0.1:" + address.port;
  server.unref();
  return {
    url: "http://" + host, token, capabilities, clearPages,
    close() {
      if (closing) return;
      closing = true;
      server.close();
      clearPages();
      server.closeAllConnections();
    },
  };
}

module.exports = { startRenderBridge, sessionEvents };
