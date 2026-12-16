const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { Readable } = require("node:stream");
const test = require("node:test");
const vm = require("node:vm");
const { startRenderBridge, sessionEvents } = require("../app/main/render");

test("screen standby receives the initial lock state, unlock and lock, then detaches", () => {
  for (const idle of [false, true]) {
    const events = [];
    const monitor = Object.assign(new EventEmitter(), {
      getSystemIdleState: () => "locked",
      getSystemIdleTime() { assert.ok(idle); return 42; },
    });
    const response = Object.assign(new EventEmitter(), {
      writeHead(code) { assert.equal(code, 200); },
      write(line) { events.push(JSON.parse(line.slice(5))); },
    });
    try {
      sessionEvents(response, idle, monitor);
      monitor.emit("unlock-screen");
      monitor.emit("lock-screen");
      assert.deepEqual(events, [true, false, true].map(locked => ({ locked, seconds:idle ? 42 : 0 })));
    } finally {
      response.emit("close");
    }
    assert.equal(monitor.listenerCount("lock-screen"), 0);
    assert.equal(monitor.listenerCount("unlock-screen"), 0);
  }
});

test("an unknown initial session stays unconfirmed until the desktop reports unlock", () => {
  const monitor = Object.assign(new EventEmitter(), { getSystemIdleState: () => "unknown" });
  const events = [];
  const response = Object.assign(new EventEmitter(), {
    writeHead() {},
    write(line) { events.push(JSON.parse(line.slice(5)).locked); },
  });
  try {
    sessionEvents(response, false, monitor);
    monitor.emit("unlock-screen");
    assert.deepEqual(events, [null, false]);
  } finally {
    response.emit("close");
  }
});

function representation(w, h, scale = 1) {
  return {
    getScaleFactors: () => [scale],
    getSize: () => ({ width: w / scale, height: h / scale }),
    toBitmap: () => Buffer.alloc(w * h * 4, 9),
    toPNG: () => Buffer.from(`png:${w}x${h}`),
    resize: ({ width, height }) => representation(width, height),
  };
}

async function fixture(t) {
  const windows = [];
  const server = Object.assign(new EventEmitter(), {
    listen(port, addr, ready) { assert.deepEqual([port, addr], [0, "127.0.0.1"]); ready(); },
    address: () => ({ port: 37612 }),
    unref() {}, close() { this.closed = true; }, closeAllConnections() { this.disconnected = true; },
  });
  const session = Object.assign(new EventEmitter(), {
    setPermissionRequestHandler(fn) { this.request = fn; },
    setPermissionCheckHandler(fn) { this.check = fn; },
    setDevicePermissionHandler(fn) { this.device = fn; },
    setDisplayMediaRequestHandler(fn) { this.display = fn; },
    webRequest: { onBeforeRequest(fn) { this.before = fn; } },
  });
  class Window extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.calls = [];
      this.webContents = Object.assign(new EventEmitter(), {
        session,
        getFrameRate: () => 60,
        setFrameRate: fps => { this.rates.push(fps); },
        setAudioMuted() {},
        setWindowOpenHandler(fn) { this.open = fn; },
        async loadURL(url) { this.url = url; },
        capturePage: async () => representation(options.width * 2, options.height * 2, 2),
        debugger: Object.assign(new EventEmitter(), {
          attach: version => assert.equal(version, "1.3"),
          sendCommand: async (method, params) => {
            this.calls.push([method, params]);
            if (method === "Runtime.evaluate") return { result: { value: false } };
            return { method };
          },
        }),
      });
      this.rates = [];
      windows.push(this);
    }
    destroy() { assert.ok(!this.closed); this.closed = true; this.emit("closed"); }
    isDestroyed() { return !!this.closed; }
  }
  const bridge = await startRenderBridge({
    BrowserWindow: Window, createServer(handler) { server.handle = handler; return server; },
    nativeImage: { createFromBitmap(buf, { width, height, scaleFactor }) {
      assert.equal(buf.length, width * height * 4);
      assert.equal(scaleFactor, 1);
      return representation(width, height);
    } },
  });
  t.after(() => bridge.close());
  async function request(method, url, body, headers = {}) {
    const req = Object.assign(Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []), {
      url, method, headers: { host: new URL(bridge.url).host, "x-neos75-render-token": bridge.token, ...headers },
    });
    const res = Object.assign(new EventEmitter(), {
      chunks: [],
      writeHead(code, values) { this.code = code; this.headers = values; this.headersSent = true; },
      write(chunk) { this.chunks.push(Buffer.from(chunk)); },
      end(chunk) { if (chunk) this.write(chunk); this.ended = true; this.emit("close"); },
      json() { return JSON.parse(Buffer.concat(this.chunks)); },
    });
    await server.handle(req, res);
    return res;
  }
  return { bridge, server, session, windows, request };
}

test("loopback only, exact Host and a private render token are required even for health", async t => {
  const { request, windows } = await fixture(t);
  assert.equal((await request("GET", "/health")).json().ok, true);
  for (const host of ["localhost:37612", "127.0.0.1:99", "example.com:37612"]) {
    assert.equal((await request("POST", "/pages", {}, { host })).code, 403);
  }
  for (const token of ["", "0".repeat(64)]) {
    assert.equal((await request("POST", "/pages", {}, { "x-neos75-render-token": token })).code, 401);
  }
  assert.equal(windows.length, 0);
});

test("widget session, main-frame navigation and debugger are isolated", async t => {
  const { request, windows, session } = await fixture(t);
  const { id } = (await request("POST", "/pages", { width: 4, height: 3, scale: 2 })).json();
  const page = "/pages/" + id;
  const win = windows[0], wc = win.webContents;
  assert.deepEqual(win.options, { width: 4, height: 3, show: false, useContentSize: true, webPreferences: {
    offscreen: true, sandbox: true, contextIsolation: true, nodeIntegration: false, backgroundThrottling: false,
    webSecurity: true, partition: "neos75-widget-render",
  } });
  assert.deepEqual(wc.open(), { action: "deny" });
  assert.equal(session.check(), false);
  assert.equal(session.device(), false);
  session.request(null, "media", answer => assert.equal(answer, false));
  session.display({}, answer => assert.deepEqual(answer, {}));
  assert.deepEqual(win.calls.slice(1), [
    ["Emulation.setDeviceMetricsOverride", { width: 4, height: 3, deviceScaleFactor: 2, mobile: false }],
    ["Emulation.setFocusEmulationEnabled", { enabled: true }],
  ]);
  for (const url of ["about:blank", "file:///a.html", "http://127.0.0.1:9876/a"]) {
    assert.equal((await request("POST", page + "/goto", { url })).code, 200);
    assert.equal(wc.url, url);
  }
  for (const url of ["https://example.org", "data:text/html,hi", "http://127.0.0.1.example.org:1234/"]) {
    assert.equal((await request("POST", page + "/goto", { url })).code, 403);
    for (const event of ["will-navigate", "will-redirect"]) {
      let denied = false;
      wc.emit(event, { url, isMainFrame: true, preventDefault() { denied = true; } });
      assert.ok(denied);
    }
  }
  for (const [url, resourceType, blocked] of [
    ["file:///data/service.json", "xhr", true], ["file:///data/%73ervice.JSON", "subFrame", true],
    ["http://127.0.0.1:37612/health", "xhr", true], ["http://127.0.0.1:37612/pages", "image", true],
    ["http://127.0.0.1:37612/", "mainFrame", true], ["https://example.org/", "mainFrame", true],
    ["file:///design/widgets/data.js", "script", false], ["file:///design/vendor/font.woff", "font", false],
    ["http://127.0.0.1:9876/token/media", "media", false],
  ]) session.webRequest.before({ url, resourceType }, ({ cancel }) => assert.equal(cancel, blocked));
  assert.deepEqual((await request("POST", page + "/cdp", { method: "CSS.enable" })).json(), { method: "CSS.enable" });
  assert.equal((await request("POST", page + "/evaluate", { function: "d => d", arg: false, timeout: 7 })).json(), false);
  assert.deepEqual(win.calls.at(-1)[1], { expression: "(d => d)(false)", returnByValue: true, awaitPromise: true, timeout: 7000 });
});

test("pending navigation requires a committed, parsed document and propagates load failures", async t => {
  const { windows, request } = await fixture(t);
  const { id } = (await request("POST", "/pages", {})).json();
  const wc = windows[0].webContents;
  const goto = () => request("POST", "/pages/" + id + "/goto", {
    url: "file:///pending.html", timeout: 0.005, allow_pending: true,
  });
  wc.loadURL = () => new Promise(() => {});
  assert.equal((await goto()).code, 408);
  wc.loadURL = () => { wc.emit("did-navigate"); return new Promise(() => {}); };
  assert.equal((await goto()).code, 408);
  wc.debugger.sendCommand = async () => ({ result: { value: true } });
  assert.equal((await goto()).code, 200);
  wc.loadURL = async () => { throw new Error("navigation failed"); };
  assert.match((await goto()).json().error, /navigation failed/);
  assert.equal(wc.listenerCount("did-navigate"), 0);
});

test("Retina capture produces a single physical viewport for both formats", async t => {
  const { request } = await fixture(t);
  const { id } = (await request("POST", "/pages", {})).json();
  const shot = "/pages/" + id + "/screenshot?format=";
  const bgra = await request("GET", shot + "bgra");
  assert.equal(bgra.chunks[0].length, 480 * 360 * 4);
  assert.equal(bgra.headers["Content-Type"], "application/octet-stream");
  assert.equal((await request("GET", shot + "png")).chunks[0].toString(), "png:480x360");
});

test("live capture waits through paint and still completes if animation callbacks stop", async t => {
  const { request, windows } = await fixture(t);
  const { id } = (await request("POST", "/pages", {})).json();
  const wc = windows[0].webContents;
  const calls = [];
  let paused = false;
  wc.debugger.sendCommand = async (method, params) => {
    assert.equal(method, "Runtime.evaluate");
    assert.equal(params.awaitPromise, true);
    await vm.runInNewContext(params.expression, {
      setTimeout, clearTimeout,
      requestAnimationFrame(cb) {
        if (!paused) queueMicrotask(() => { calls.push("frame"); cb(); });
      },
    });
  };
  wc.capturePage = async (rect, options) => {
    assert.deepEqual(rect, { x: 0, y: 0, width: 480, height: 360 });
    assert.equal(options.stayHidden, true);
    calls.push("capture");
    return representation(480, 360);
  };
  const shot = "/pages/" + id + "/screenshot?format=bgra";
  assert.equal((await request("GET", shot)).code, 200);
  assert.deepEqual(calls, ["frame", "frame", "capture"]);
  paused = true;
  assert.equal((await request("GET", shot)).code, 200);
  assert.deepEqual(calls, ["frame", "frame", "capture", "capture"]);
});

test("fast offscreen paint is scoped to the live tab and released on inactivity or close", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { request, windows } = await fixture(t);
  const page = "/pages/" + (await request("POST", "/pages", {})).json().id;
  const shot = page + "/screenshot?format=";
  await request("GET", shot + "png");
  assert.deepEqual(windows[0].rates, []);
  await request("GET", shot + "bgra");
  t.mock.timers.tick(100);
  await request("GET", shot + "bgra");
  t.mock.timers.tick(100);
  assert.deepEqual(windows[0].rates, [240]);
  t.mock.timers.tick(100);
  assert.deepEqual(windows[0].rates, [240, 60]);
  await request("GET", shot + "bgra");
  await request("DELETE", page);
  t.mock.timers.tick(500);
  assert.deepEqual(windows[0].rates, [240, 60, 240]);
});

test("CDP diagnostics and crashes stream until page deletion or app shutdown", async t => {
  const { request, bridge, windows, server } = await fixture(t);
  const pages = await Promise.all([0, 1].map(async () => "/pages/" + (await request("POST", "/pages", {})).json().id));
  const streams = await Promise.all(pages.map(page => request("GET", page + "/events")));
  const wc = windows[0].webContents;
  wc.debugger.emit("message", {}, "Network.loadingFailed", { requestId: "1" });
  wc.emit("render-process-gone", {}, { reason: "crashed" });
  assert.deepEqual(streams[0].chunks.slice(1).map(chunk => JSON.parse(chunk.toString().slice(6))), [
    { method: "Network.loadingFailed", params: { requestId: "1" } },
    { method: "Inspector.targetCrashed", params: { reason: "crashed" } },
  ]);
  assert.equal(streams[1].chunks.length, 1);
  await request("DELETE", pages[0]);
  assert.equal((await request("GET", pages[0] + "/events")).code, 404);
  assert.ok(streams[0].ended && !streams[1].ended);
  bridge.close();
  bridge.close();
  assert.ok(streams[1].ended && server.closed && server.disconnected);
  assert.ok(windows.every(w => w.closed));
});

test("clearing a service's pages closes every SSE client while the bridge accepts replacement pages", async t => {
  const { request, bridge, windows } = await fixture(t);
  for (const clear of [() => bridge.clearPages(), () => request("DELETE", "/pages")]) {
    const ids = await Promise.all([1, 2].map(async () => (await request("POST", "/pages", {})).json().id));
    const streams = await Promise.all(ids.map(id => request("GET", "/pages/" + id + "/events")));
    await clear();
    assert.ok(windows.every(w => w.closed));
    assert.ok(streams.every(s => s.ended));
    for (const id of ids) assert.equal((await request("GET", "/pages/" + id + "/events")).code, 404);
  }
  assert.equal((await request("POST", "/pages", {})).code, 200);
});
