"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");

test("V5 live screen brightness slider and hardware diagnostics follow modern-web-guidance & progressive disclosure", () => {
  const html = fs.readFileSync(path.join(ROOT, "app", "renderer", "index.html"), "utf8");
  const css = fs.readFileSync(path.join(ROOT, "app", "renderer", "styles.css"), "utf8");
  const appJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "app.js"), "utf8");

  // Native labeled <input type="range"> with aria-valuetext and compact quick buttons.
  assert.match(html, /id="screen-brightness"/);
  assert.match(html, /<label[^>]*for="screen-bl-slider"/);
  assert.match(html, /<input\s+type="range"[^>]*id="screen-bl-slider"[^>]*min="0"[^>]*max="100"[^>]*aria-valuetext=/);
  assert.match(html, /id="screen-bl-off"/);
  assert.match(html, /id="screen-bl-reset"/);

  // Folded <details id="screen-details"> carries V5 transport & hardware diag rows.
  assert.match(html, /<details\s+class="screen-details"\s+id="screen-details">/);
  assert.match(html, /id="f-transport"/);
  assert.match(html, /id="f-hwdiag"/);

  // CSS slider contract: separate WebKit/Firefox pseudo-elements, progress() + @supports not fallback, visible focus ring.
  assert.match(css, /\.bl-slider\s*\{[\s\S]*progress\(var\(--control-value\)/);
  assert.match(css, /@supports\s+not\s*\(opacity:\s*progress\(1,\s*0,\s*100\)\)/);
  assert.match(css, /\.bl-slider::-webkit-slider-thumb\s*\{[\s\S]*margin-block-start:\s*calc\(\(var\(--slider-track-size\)\s*-\s*var\(--slider-thumb-size\)\)\s*\/\s*2\)/);
  assert.match(css, /\.bl-slider::-moz-range-thumb\s*\{/);
  assert.doesNotMatch(css, /::-webkit-slider-thumb\s*,\s*[^\n]*::-moz-range-thumb/);
  assert.match(css, /\.bl-slider:focus-visible\s*\{[^}]*outline:/);

  // SSE handlers and the dual HID update notice.
  assert.match(appJs, /case\s+"backlight":/);
  assert.match(appJs, /case\s+"button":/);
  assert.match(appJs, /case\s+"screen_action":/);
  assert.match(appJs, /\/api\/screen\/backlight/);
  assert.match(appJs, /\/api\/screen\/diag/);
  assert.match(appJs, /双通道 HID 可加快实时画面传输/);
  assert.match(html, /双通道 HID 可加快实时画面传输/);
});

test("renderScreenBrightness and renderScreenDetails adapt cleanly across V5 running, stock page, 0% off, and V4", () => {
  const appJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "app.js"), "utf8");
  const start = appJs.indexOf("function syncBrightnessSlider(");
  const end = appJs.indexOf("function jumpToFirmwareUpgrade(");
  assert.ok(start > 0 && end > start, "V5 screen brightness and diag helpers must exist in app.js");
  const snippet = appJs.slice(start, end);

  const makeEl = (extra = {}) => {
    const classes = new Set();
    const attrs = new Map();
    const props = new Map();
    return {
      value: "80",
      min: "0",
      max: "100",
      textContent: "",
      title: "",
      disabled: false,
      open: false,
      style: {
        setProperty: (k, v) => props.set(k, v),
        getPropertyValue: k => props.get(k) || "",
      },
      classList: {
        toggle: (cls, force) => (force ? classes.add(cls) : classes.delete(cls)),
        contains: cls => classes.has(cls),
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: k => attrs.get(k) ?? null,
      ...extra,
    };
  };

  const els = {
    "#screen-brightness": makeEl(),
    "#screen-bl-slider": makeEl(),
    "#screen-bl-val": makeEl(),
    "#screen-bl-off": makeEl(),
    "#screen-bl-reset": makeEl(),
    "#screen-details": makeEl(),
    "#f-transport": makeEl(),
    "#f-hwdiag": makeEl(),
  };
  const v5Rows = [makeEl(), makeEl(), makeEl(), makeEl()];
  const S = {
    view: "screen",
    status: null,
    blLastNonZero: 80,
    blDragging: false,
    blTimer: null,
    blHasQueued: false,
    blQueued: null,
    blInflight: false,
    hwDiag: null,
    hwDiagTimer: null,
    hwDiagInflight: false,
  };
  const ctx = {
    S,
    $: sel => els[sel] || null,
    $$: sel => (sel === ".v5-diag-row" ? v5Rows : []),
    api: async () => ({}),
    toast: () => {},
    errMessage: e => String(e),
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
  };
  vm.runInNewContext(
    `${snippet}; this.renderScreenBrightness = renderScreenBrightness; this.renderScreenDetails = renderScreenDetails;`,
    ctx,
  );

  // 1. V4 device (no live_backlight / hw_diag): brightness bar and V5 diag rows stay hidden.
  S.status = {
    runner: { state: "running", visible: true },
    device: { capabilities: { patch_version: 4, live_backlight: false, hw_diag: false } },
  };
  ctx.renderScreenBrightness();
  ctx.renderScreenDetails();
  assert.equal(els["#screen-brightness"].classList.contains("hidden"), true);
  assert.ok(v5Rows.every(r => r.classList.contains("hidden")));

  // 2. V5 running at stock 80%: visible, slider=80, reset hidden, off button reads "息屏".
  S.status = {
    runner: { state: "running", visible: true },
    device: {
      backlight: { percent: 80, override: false, stock_percent: 80 },
      capabilities: {
        patch_version: 5, direct_fb: true, batch_region: true, solid_fill: true,
        live_backlight: true, hw_diag: true, rx_ring_slots: 64,
      },
    },
  };
  S.hwDiag = { flips: 120, dma2d_ops: 34, ring_peak: 6, overflow_count: 0 };
  ctx.renderScreenBrightness();
  ctx.renderScreenDetails();
  assert.equal(els["#screen-brightness"].classList.contains("hidden"), false);
  assert.equal(els["#screen-bl-slider"].value, "80");
  assert.equal(els["#screen-bl-slider"].style.getPropertyValue("--control-value"), "80");
  assert.equal(els["#screen-bl-slider"].getAttribute("aria-valuetext"), "80%（原厂）");
  assert.equal(els["#screen-bl-off"].textContent, "息屏");
  assert.equal(els["#screen-bl-reset"].classList.contains("hidden"), true);
  assert.ok(v5Rows.every(r => !r.classList.contains("hidden")));
  assert.equal(els["#f-transport"].textContent, "V5 直驱双缓冲 · 批量局部 · 硬件填充");
  assert.equal(els["#f-hwdiag"].textContent, "翻转 120 · DMA2D 34 · 队列峰值 6/64 · 丢包 0");

  // 3. V5 dimmed to 0% (screen off): off button switches to "亮屏" and shows "原厂" reset pill.
  S.status.device.backlight = { percent: 0, override: true, stock_percent: 80 };
  ctx.renderScreenBrightness();
  assert.equal(els["#screen-bl-slider"].value, "0");
  assert.equal(els["#screen-bl-slider"].getAttribute("aria-valuetext"), "0%（已息屏）");
  assert.equal(els["#screen-bl-off"].textContent, "亮屏");
  assert.equal(els["#screen-bl-reset"].classList.contains("hidden"), false);

  // 4. V5 on stock page (visible=false): controls stay laid out cleanly but disabled.
  S.status.runner.visible = false;
  ctx.renderScreenBrightness();
  assert.equal(els["#screen-brightness"].classList.contains("stock-paused"), true);
  assert.equal(els["#screen-bl-slider"].disabled, true);
  assert.equal(els["#screen-bl-off"].disabled, true);

  // Firmware capability does not prove the current host is sending over both pipes.
  S.status.device.capabilities.patch_version = 6;
  S.status.device.capabilities.dual_hid = true;
  S.status.device.dual_hid = { active: true, frames: 7 };
  ctx.renderScreenDetails();
  assert.match(els["#f-transport"].textContent, /^V6 直驱双缓冲 · 双通道 HID/);
  S.status.device.dual_hid.active = false;
  ctx.renderScreenDetails();
  assert.match(els["#f-transport"].textContent, /^V6 直驱双缓冲 · 单通道 HID/);
  assert.doesNotMatch(els["#f-transport"].textContent, /双通道 HID/);
});
