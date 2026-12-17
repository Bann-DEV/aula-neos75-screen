"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const read = file => fs.readFileSync(path.join(root, file), "utf8");

class Element {
  constructor(tag, id = "") {
    this.tag = tag;
    this.id = id;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.textContent = "";
    this.innerHTML = "";
    this.value = "";
    this.title = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.attrs = new Map();
    this.classes = new Set();
    this.listeners = new Map();
    this.classList = {
      add: (...c) => c.forEach(x => this.classes.add(x)),
      remove: (...c) => c.forEach(x => this.classes.delete(x)),
      toggle: (c, force) => {
        const on = force === undefined ? !this.classes.has(c) : Boolean(force);
        if (on) this.classes.add(c);
        else this.classes.delete(c);
        return on;
      },
      contains: c => this.classes.has(c),
    };
  }
  get className() { return [...this.classes].join(" "); }
  set className(v) { this.classes = new Set(String(v || "").split(/\s+/).filter(Boolean)); }
  get firstChild() { return this.children[0] || null; }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.children.push(node); return node; }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attrs.set(k, String(v)); this[k] = String(v); }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  removeAttribute(k) { this.attrs.delete(k); delete this[k]; }
  toggleAttribute(k, force) {
    const on = force === undefined ? !this.attrs.has(k) : Boolean(force);
    if (on) this.setAttribute(k, "");
    else this.removeAttribute(k);
    return on;
  }
  addEventListener(evt, fn) {
    if (!this.listeners.has(evt)) this.listeners.set(evt, []);
    this.listeners.get(evt).push(fn);
  }
  focus() {}
}

function createCapabilitiesHarness(platform = "win32") {
  const byId = new Map();
  const make = (id, tag = "div") => {
    const el = new Element(tag, id);
    byId.set(id, el);
    return el;
  };

  make("s-capabilities", "section").hidden = true;
  make("s-general", "section");
  make("toast", "div").classList.add("hidden");

  // Settings nav buttons
  const navGeneral = new Element("button");
  navGeneral.dataset.settings = "general";
  navGeneral.setAttribute("aria-controls", "s-general");
  navGeneral.setAttribute("aria-pressed", "true");
  const navCaps = new Element("button");
  navCaps.dataset.settings = "capabilities";
  navCaps.setAttribute("aria-controls", "s-capabilities");
  navCaps.setAttribute("aria-pressed", "false");

  // Weather
  make("cap-weather-state", "span").classList.add("chip", "hidden");
  make("cap-weather-city", "input");
  make("cap-weather-save", "button");
  make("cap-weather-refresh", "button");

  // Calendar
  make("cap-calendar-state", "span").classList.add("chip", "hidden");
  make("cap-calendar-desc", "div");
  make("cap-calendar-refresh", "button");
  make("cap-calendar-ics-box", "div");
  make("cap-calendar-url", "input");
  make("cap-calendar-url-save", "button");
  make("cap-calendar-local-fold", "details");
  make("cap-calendar-path", "input");
  make("cap-calendar-pick", "button");
  make("cap-calendar-path-clear", "button").classList.add("hidden");

  const calSourceBtns = ["auto", "system", "ics"].map(src => {
    const b = new Element("button");
    b.dataset.source = src;
    if (src === "auto") b.classList.add("active");
    return b;
  });

  // Lyrics
  make("cap-lyrics-state", "span").classList.add("chip", "hidden");
  const lyricsOnline = make("cap-lyrics-online", "input");
  lyricsOnline.checked = true;
  make("cap-lyrics-dir", "input");
  make("cap-lyrics-pick", "button");
  make("cap-lyrics-clear", "button").classList.add("hidden");

  // Media history
  make("cap-history-state", "span").classList.add("chip", "hidden");
  const historyEnabled = make("cap-history-enabled", "input");
  historyEnabled.checked = true;
  const historyClear = make("cap-history-clear", "button");
  historyClear.disabled = true;
  historyClear.textContent = "清空历史";
  const historyTtlBtns = ["24", "168", "720", "0"].map(ttl => {
    const b = new Element("button");
    b.dataset.ttl = ttl;
    if (ttl === "168") b.classList.add("active");
    return b;
  });

  // Typing
  make("cap-typing-state", "span").classList.add("chip", "hidden");
  make("cap-typing-enabled", "input");

  const pickCalls = { file: [], folder: 0 };
  let nextPickedFile = null;
  let nextPickedFolder = null;

  const doc = {
    activeElement: null,
    documentElement: { dataset: {} },
    createElement: tag => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    getElementById: id => byId.get(id) || null,
    querySelector: sel => {
      if (sel.startsWith("#")) return byId.get(sel.slice(1)) || null;
      return null;
    },
    querySelectorAll: sel => {
      if (sel === "#cap-calendar-source button[data-source]") return calSourceBtns;
      if (sel === "#cap-history-ttl button[data-ttl]") return historyTtlBtns;
      if (sel === "#settings-nav button") return [navGeneral, navCaps];
      return [];
    },
  };

  const context = vm.createContext({
    requestAnimationFrame() {},
    setTimeout,
    clearTimeout,
    URLSearchParams,
    structuredClone,
    document: doc,
    window: {
      matchMedia: () => ({ matches: false, addEventListener() {} }),
      addEventListener() {},
      neos: {
        platform,
        info: () => new Promise(() => {}),
        pickFile: async exts => { pickCalls.file.push(Array.from(exts || [])); return nextPickedFile; },
        pickFolder: async () => { pickCalls.folder++; return nextPickedFolder; },
      },
    },
  });

  for (const name of ["troubleshoot", "keyboard", "app"]) {
    vm.runInContext(read(`app/renderer/${name}.js`), context);
  }
  const run = code => vm.runInContext(code, context);
  run('S.base = "http://127.0.0.1:47575"; S.token = "tok"; wireCapabilities();');

  return {
    context,
    run,
    doc,
    byId,
    calSourceBtns,
    historyTtlBtns,
    navGeneral,
    navCaps,
    pickCalls,
    setNextPickedFile(v) { nextPickedFile = v; },
    setNextPickedFolder(v) { nextPickedFolder = v; },
  };
}

test("Settings HTML includes restrained 页面数据源 panel with system-calendar-first controls and opt-in typing privacy copy", () => {
  const html = read("app/renderer/index.html");
  assert.match(html, /data-settings="capabilities"\s+aria-controls="s-capabilities"/);
  assert.match(html, /id="s-capabilities"/);
  assert.match(html, /id="cap-weather-city"/);
  assert.match(html, /id="cap-weather-refresh"/);
  assert.match(html, /id="cap-calendar-source"[^>]*role="radiogroup"/);
  assert.match(html, /data-source="auto"[^>]*>自动（系统日历优先）</);
  assert.match(html, /data-source="system"[^>]*>仅系统日历</);
  assert.match(html, /data-source="ics"[^>]*>仅订阅链接</);
  assert.match(html, /id="cap-calendar-url"/);
  assert.match(html, /<details[^>]*id="cap-calendar-local-fold"/);
  assert.match(html, /id="cap-calendar-pick"/);
  assert.match(html, /id="cap-lyrics-dir"/);
  assert.match(html, /id="cap-lyrics-online"/);
  assert.match(html, /id="cap-history-enabled"/);
  assert.match(html, /id="cap-history-ttl"[^>]*role="radiogroup"/);
  assert.match(html, /data-ttl="24"[^>]*>24 小时</);
  assert.match(html, /data-ttl="168"[^>]*>7 天</);
  assert.match(html, /data-ttl="720"[^>]*>30 天</);
  assert.match(html, /data-ttl="0"[^>]*>永久</);
  assert.match(html, /id="cap-history-clear"/);
  assert.match(html, /id="cap-typing-enabled"/);
  assert.match(html, /绝不记录键值或字符/);
  assert.doesNotMatch(html, /data-cap="timer"/);
  assert.doesNotMatch(html, /data-cap="input"/);
  assert.doesNotMatch(html, /id="cap-timer-/);
  assert.doesNotMatch(html, /id="cap-input-/);
  assert.match(html, /class="mirror-controls"[\s\S]*?<div class="screen-actions hidden" id="screen-actions" role="group" aria-label="当前页面控制"><\/div>[\s\S]*?<form class="screen-options hidden" id="screen-options"/);
});

test("loadCapabilities renders weather, calendar (system-first & states), lyrics, and opt-in typing", async () => {
  const h = createCapabilitiesHarness("darwin");
  const calls = [];
  h.context.api = async (method, route, body) => {
    calls.push([method, route, body]);
    if (method === "GET" && route === "/api/capabilities") {
      return {
        v: 1,
        capabilities: [
          { name: "weather", state: "stale", enabled: true, config: { enabled: true, city: "香港" }, error: "offline" },
          { name: "calendar", state: "permission_required", enabled: true, config: { enabled: true, source: "auto", ics_url: "", ics_path: "" }, error: null },
          { name: "lyrics", state: "ready", enabled: true, config: { enabled: true, lyrics_dir: "/music/lrc", online: false }, error: null },
          { name: "media_history", state: "ready", enabled: true, count: 4, config: { enabled: true, max_items: 8, ttl_hours: 720 }, error: null },
          { name: "typing", state: "disabled", enabled: false, config: { enabled: false }, error: null },
        ],
        external_families: ["agent", "custom", "status"],
      };
    }
    return {};
  };

  await h.run("loadCapabilities()");
  assert.deepEqual(calls, [["GET", "/api/capabilities", undefined]]);

  assert.equal(h.byId.get("cap-weather-city").value, "香港");
  assert.equal(h.byId.get("cap-weather-state").textContent, "使用缓存");
  assert.ok(h.byId.get("cap-weather-state").classList.contains("warn"));

  assert.equal(h.byId.get("cap-calendar-state").textContent, "需日历权限");
  assert.match(h.byId.get("cap-calendar-desc").textContent, /隐私与安全性.*日历/);
  assert.ok(!h.byId.get("cap-calendar-ics-box").classList.contains("hidden"));
  assert.equal(h.calSourceBtns[0].classList.contains("active"), true);
  assert.equal(h.calSourceBtns[1].classList.contains("active"), false);

  assert.equal(h.byId.get("cap-lyrics-dir").value, "/music/lrc");
  assert.equal(h.byId.get("cap-lyrics-online").checked, false);
  assert.ok(!h.byId.get("cap-lyrics-clear").classList.contains("hidden"));
  assert.equal(h.byId.get("cap-lyrics-state").textContent, "已就绪");

  assert.equal(h.byId.get("cap-history-enabled").checked, true);
  assert.equal(h.byId.get("cap-history-state").textContent, "已缓存 4 条");
  assert.ok(h.byId.get("cap-history-state").classList.contains("on"));
  assert.equal(h.byId.get("cap-history-clear").disabled, false);
  assert.equal(h.historyTtlBtns[2].classList.contains("active"), true);
  assert.equal(h.historyTtlBtns[1].classList.contains("active"), false);

  assert.equal(h.byId.get("cap-typing-enabled").checked, false);
  assert.ok(h.byId.get("cap-typing-state").classList.contains("hidden"));

  // Switching tab via selectSettings("capabilities") reveals panel and refreshes capabilities.
  h.run('selectSettings("capabilities")');
  assert.equal(h.byId.get("s-capabilities").hidden, false);
  assert.equal(h.byId.get("s-general").hidden, true);
  assert.equal(calls.length, 2);

  // Incoming SSE `capability` event updates the open Settings panel live without waiting for reload.
  let sseInstance = null;
  h.context.EventSource = class FakeEventSource {
    constructor(u) { this.url = u; this.readyState = 1; sseInstance = this; }
    close() { this.readyState = 2; }
  };
  h.run('S.view = "settings"; connectEvents();');
  assert.ok(sseInstance && typeof sseInstance.onmessage === "function");
  sseInstance.onmessage({
    data: JSON.stringify({
      type: "capability",
      name: "typing",
      capability: { name: "typing", state: "idle", enabled: true, config: { enabled: true }, error: null },
    }),
  });
  assert.equal(h.byId.get("cap-typing-enabled").checked, true);
  assert.equal(h.byId.get("cap-typing-state").textContent, "已开启");
});

test("saving weather, calendar, lyrics, typing, and triggering refresh calls exact capability API routes", async () => {
  const h = createCapabilitiesHarness("win32");
  const calls = [];
  const state = {
    weather: { name: "weather", state: "ready", enabled: true, config: { enabled: true, city: "香港" }, error: null },
    calendar: { name: "calendar", state: "ready", backend: "system", enabled: true, config: { enabled: true, source: "auto", ics_url: "", ics_path: "" }, error: null },
    lyrics: { name: "lyrics", state: "idle", enabled: true, config: { enabled: true, lyrics_dir: "", online: true }, error: null },
    media_history: { name: "media_history", state: "ready", enabled: true, count: 3, config: { enabled: true, max_items: 8, ttl_hours: 168 }, error: null },
    typing: { name: "typing", state: "disabled", enabled: false, config: { enabled: false }, error: null },
  };

  let failTyping = false;
  h.context.api = async (method, route, body) => {
    calls.push([method, route, body === undefined ? undefined : JSON.parse(JSON.stringify(body))]);
    if (method === "GET" && route === "/api/capabilities") {
      return { v: 1, capabilities: Object.values(state), external_families: ["agent", "custom", "status"] };
    }
    if (method === "PUT" && route.startsWith("/api/capabilities/")) {
      const name = decodeURIComponent(route.slice("/api/capabilities/".length));
      if (name === "typing" && failTyping) throw new Error("拒绝开启");
      const cur = state[name];
      cur.config = { ...cur.config, ...body };
      if (Object.hasOwn(body, "enabled")) {
        cur.enabled = body.enabled;
        cur.state = body.enabled ? "idle" : "disabled";
      }
      return JSON.parse(JSON.stringify(cur));
    }
    if (method === "POST" && route.endsWith("/refresh")) {
      const name = decodeURIComponent(route.slice("/api/capabilities/".length, -"/refresh".length));
      state[name].state = "ready";
      return JSON.parse(JSON.stringify(state[name]));
    }
    if (method === "POST" && route.endsWith("/clear")) {
      const name = decodeURIComponent(route.slice("/api/capabilities/".length, -"/clear".length));
      state[name].count = 0;
      state[name].state = state[name].enabled ? "empty" : "disabled";
      return JSON.parse(JSON.stringify(state[name]));
    }
    return {};
  };

  await h.run("loadCapabilities()");
  calls.length = 0;

  // 1. Weather: IME Enter ignored, normal Enter saves, dirty city flushes before refresh.
  const cityInput = h.byId.get("cap-weather-city");
  cityInput.value = " 上海 ";
  let prevented = false;
  cityInput.onkeydown({ key: "Enter", isComposing: true, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  assert.equal(calls.length, 0);

  cityInput.onkeydown({ key: "Enter", isComposing: false, preventDefault() { prevented = true; } });
  await new Promise(r => setImmediate(r));
  assert.equal(prevented, true);
  assert.deepEqual(calls[0], ["PUT", "/api/capabilities/weather", { city: "上海" }]);

  cityInput.value = "Tokyo";
  await h.byId.get("cap-weather-refresh").onclick();
  assert.deepEqual(calls.slice(1), [
    ["PUT", "/api/capabilities/weather", { city: "Tokyo" }],
    ["POST", "/api/capabilities/weather/refresh", undefined],
  ]);

  // 2. Calendar: switch to system-only hides ICS box; switch to ics reveals it; save URL; pick local .ics; clear; refresh.
  calls.length = 0;
  h.calSourceBtns[1].onclick(); // system
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[0], ["PUT", "/api/capabilities/calendar", { source: "system" }]);
  assert.ok(h.byId.get("cap-calendar-ics-box").classList.contains("hidden"));

  h.calSourceBtns[2].onclick(); // ics
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[1], ["PUT", "/api/capabilities/calendar", { source: "ics" }]);
  assert.ok(!h.byId.get("cap-calendar-ics-box").classList.contains("hidden"));

  h.byId.get("cap-calendar-url").value = "https://calendar.example/work.ics";
  h.byId.get("cap-calendar-url-save").onclick();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[2], ["PUT", "/api/capabilities/calendar", { ics_url: "https://calendar.example/work.ics" }]);

  h.setNextPickedFile("D:/cal/team.ics");
  await h.byId.get("cap-calendar-pick").onclick();
  assert.deepEqual(h.pickCalls.file, [["ics"]]);
  assert.deepEqual(calls[3], ["PUT", "/api/capabilities/calendar", { ics_path: "D:/cal/team.ics" }]);
  assert.equal(h.byId.get("cap-calendar-local-fold").open, true);
  assert.ok(!h.byId.get("cap-calendar-path-clear").classList.contains("hidden"));

  h.byId.get("cap-calendar-path-clear").onclick();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[4], ["PUT", "/api/capabilities/calendar", { ics_path: "" }]);
  assert.ok(h.byId.get("cap-calendar-path-clear").classList.contains("hidden"));

  await h.byId.get("cap-calendar-refresh").onclick();
  assert.deepEqual(calls[5], ["POST", "/api/capabilities/calendar/refresh", undefined]);

  // 3. Lyrics: toggle online, pick folder, clear folder.
  calls.length = 0;
  h.byId.get("cap-lyrics-online").checked = false;
  h.byId.get("cap-lyrics-online").onchange();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[0], ["PUT", "/api/capabilities/lyrics", { online: false }]);

  h.setNextPickedFolder("D:/Music/Lyrics");
  await h.byId.get("cap-lyrics-pick").onclick();
  assert.equal(h.pickCalls.folder, 1);
  assert.deepEqual(calls[1], ["PUT", "/api/capabilities/lyrics", { lyrics_dir: "D:/Music/Lyrics" }]);

  h.byId.get("cap-lyrics-clear").onclick();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[2], ["PUT", "/api/capabilities/lyrics", { lyrics_dir: "" }]);

  // 4. Typing: opt-in toggle on, off, and clean UI revert on server failure.
  calls.length = 0;
  const typingEl = h.byId.get("cap-typing-enabled");
  typingEl.checked = true;
  typingEl.onchange();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[0], ["PUT", "/api/capabilities/typing", { enabled: true }]);
  assert.equal(h.byId.get("cap-typing-state").textContent, "已开启");

  typingEl.checked = false;
  typingEl.onchange();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[1], ["PUT", "/api/capabilities/typing", { enabled: false }]);
  assert.ok(h.byId.get("cap-typing-state").classList.contains("hidden"));

  failTyping = true;
  typingEl.checked = true;
  typingEl.onchange();
  await new Promise(r => setImmediate(r));
  assert.equal(typingEl.checked, false, "failed opt-in write must revert the switch back to disabled");

  // 5. Media history: change TTL (including 0 = 永久), toggle enabled off/on, and clear history.
  calls.length = 0;
  h.historyTtlBtns[3].onclick(); // 0 = 永久
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[0], ["PUT", "/api/capabilities/media_history", { ttl_hours: 0 }]);
  assert.equal(h.historyTtlBtns[3].classList.contains("active"), true);
  assert.equal(h.historyTtlBtns[1].classList.contains("active"), false);

  h.historyTtlBtns[0].onclick(); // 24 小时
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[1], ["PUT", "/api/capabilities/media_history", { ttl_hours: 24 }]);
  assert.equal(h.historyTtlBtns[0].classList.contains("active"), true);

  const histSwitch = h.byId.get("cap-history-enabled");
  histSwitch.checked = false;
  histSwitch.onchange();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[2], ["PUT", "/api/capabilities/media_history", { enabled: false }]);
  assert.equal(h.byId.get("cap-history-state").textContent, "已关闭");
  assert.equal(h.historyTtlBtns[0].disabled, true);
  assert.equal(h.byId.get("cap-history-clear").disabled, false, "clear remains usable while cached items exist");

  histSwitch.checked = true;
  histSwitch.onchange();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls[3], ["PUT", "/api/capabilities/media_history", { enabled: true }]);
  assert.equal(h.byId.get("cap-history-state").textContent, "已缓存 3 条");
  assert.equal(h.historyTtlBtns[0].disabled, false);

  await h.byId.get("cap-history-clear").onclick();
  assert.deepEqual(calls[4], ["POST", "/api/capabilities/media_history/clear", undefined]);
  assert.equal(h.byId.get("cap-history-clear").disabled, true);
  assert.equal(h.byId.get("cap-history-clear").textContent, "清空历史");
  assert.ok(h.byId.get("cap-history-state").classList.contains("hidden"));
});

test("graduated design/neos pages meet production contract and design/extended prototypes are cleaned up", () => {
  const expected = {
    "neos_weather.html": { feeds: "weather:{city}", fps: "1", options: ["city", "unit"] },
    "neos_calendar.html": { feeds: "calendar", fps: "2", options: ["view"] },
    "neos_meeting.html": { feeds: "audio traffic", fps: "3", options: ["view"] },
    "neos_lyrics.html": { feeds: "lyrics", fps: null, options: ["align", "trans"] },
    "neos_typing.html": { feeds: "typing", fps: "8", options: ["scale"] },
    "neos_onair.html": { feeds: "status", fps: "4", options: ["mode", "sub"] },
  };

  for (const [name, spec] of Object.entries(expected)) {
    const html = read(`design/neos/${name}`);
    assert.doesNotMatch(html, /concept\.css|concept\.js/, `${name} must not depend on prototype assets`);
    assert.match(html, /<link\s+rel="stylesheet"\s+href="neos\.css">/, `${name} must load neos.css`);
    assert.match(html, /<script\s+src="\.\.\/widgets\/data\.js"><\/script>/, `${name} must load data.js`);
    assert.match(html, /<script\s+src="status\.js"><\/script>/, `${name} must load status.js`);
    assert.match(html, /<meta\s+name="neos75:title"\s+content="[^"]+">/, `${name} needs title meta`);
    assert.match(html, /<meta\s+name="neos75:description"\s+content="[^"]+">/, `${name} needs description meta`);
    assert.match(html, new RegExp(`data-feeds="${spec.feeds.replace(/[{}]/g, "\\$&")}"`), `${name} data-feeds mismatch`);
    assert.match(html, /data-live-options/, `${name} needs data-live-options`);
    if (spec.fps === null) {
      assert.doesNotMatch(html, /data-(?:max-)?fps\b/, `${name} should use adaptive pacing`);
    } else {
      assert.match(html, new RegExp(`data-max-fps="${spec.fps}"`), `${name} data-max-fps mismatch`);
    }
    assert.match(html, /widgetFeed\(/, `${name} must read feeds via widgetFeed()`);

    const optMatch = html.match(/<meta\s+name="neos75:options"\s+content='([\s\S]*?)'>/);
    assert.ok(optMatch, `${name} needs valid neos75:options`);
    const parsed = JSON.parse(optMatch[1]);
    assert.deepEqual(parsed.map(o => o.key), spec.options, `${name} option keys mismatch`);
  }

  for (const removed of [
    "design/extended/neos_weather.html",
    "design/extended/neos_calendar.html",
    "design/extended/neos_meeting.html",
    "design/extended/neos_lyrics.html",
    "design/extended/neos_typing.html",
    "design/extended/concept.css",
    "design/extended/concept.js",
  ]) {
    assert.equal(fs.existsSync(path.join(root, removed)), false, `${removed} should be removed after graduation`);
  }
});

test("neos_onair.html overrides displayed mode/sub via status feed and falls back cleanly on expiry", async () => {
  const html = read("design/neos/neos_onair.html");
  const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>\s*<script src="status\.js">/);
  assert.ok(scriptMatch);

  const body = new Element("body");
  const sign = new Element("div", "sign");
  const caption = new Element("div", "caption");
  const nodes = { sign, caption };
  const ctx = vm.createContext({
    location: { search: "?mode=focus&sub=%E5%86%99%E4%BB%A3%E7%A0%81", href: "file:///neos_onair.html?mode=focus&sub=%E5%86%99%E4%BB%A3%E7%A0%81" },
    URL,
    URLSearchParams,
    history: { replaceState() {} },
    setTimeout,
    document: {
      body,
      currentScript: { src: "file:///design/widgets/data.js" },
      querySelector: () => null,
      getElementById: id => nodes[id] || null,
    },
    window: {},
  });
  ctx.window = ctx;
  vm.runInContext(read("design/widgets/data.js"), ctx);
  vm.runInContext(scriptMatch[1], ctx);

  assert.equal(body.getAttribute("data-mode"), "focus");
  assert.equal(sign.textContent, "专注中");
  assert.equal(caption.textContent, "写代码");

  // External status push overrides both mode and subtitle.
  await ctx.neos75Update({
    feeds: { status: { v: 1, rev: 1, state: "ready", value: { mode: "meeting", sub: "产品评审" } } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(body.getAttribute("data-mode"), "meeting");
  assert.equal(sign.textContent, "会议中");
  assert.equal(caption.textContent, "产品评审");

  // External push without sub uses that mode's default caption rather than leaking saved focus sub.
  await ctx.neos75Update({
    feeds: { status: { v: 1, rev: 2, state: "ready", value: { mode: "away", sub: "" } } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(body.getAttribute("data-mode"), "away");
  assert.equal(sign.textContent, "暂离");
  assert.equal(caption.textContent, "稍后回来");

  // Expiry / clear seamlessly restores saved option.
  await ctx.neos75Update({
    feeds: { status: { v: 1, rev: 3, state: "empty", value: null } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(body.getAttribute("data-mode"), "focus");
  assert.equal(sign.textContent, "专注中");
  assert.equal(caption.textContent, "写代码");
});

test("neos_calendar.html distinguishes permission_required, empty, ready-no-items, and upcoming events", async () => {
  const html = read("design/neos/neos_calendar.html");
  const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>\s*<script src="status\.js">/);
  assert.ok(scriptMatch);

  const ids = ["date", "days", "message", "main", "at", "countdown", "event", "where", "later", "laterTime", "laterName"];
  const nodes = Object.fromEntries(ids.map(id => [id, new Element("div", id)]));
  for (const el of Object.values(nodes)) {
    el.style = { setProperty(k, v) { this[k] = v; } };
  }
  const body = new Element("body");
  const ctx = vm.createContext({
    location: { search: "", href: "file:///neos_calendar.html" },
    URL,
    URLSearchParams,
    history: { replaceState() {} },
    setTimeout,
    document: {
      body,
      currentScript: { src: "file:///design/widgets/data.js" },
      querySelector: () => null,
      getElementById: id => nodes[id] || null,
    },
    window: {},
  });
  ctx.window = ctx;
  vm.runInContext(read("design/widgets/data.js"), ctx);
  vm.runInContext(scriptMatch[1], ctx);

  const nowMs = new Date(2026, 11, 13, 15, 46).getTime();

  await ctx.neos75Update({
    now: nowMs,
    feeds: { calendar: { v: 1, rev: 1, state: "permission_required", value: null } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(nodes.main.hidden, true);
  assert.equal(nodes.message.hidden, false);
  assert.equal(nodes.message.textContent, "请在系统设置中允许访问日历");

  await ctx.neos75Update({
    now: nowMs,
    feeds: { calendar: { v: 1, rev: 2, state: "error", value: null } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(nodes.message.textContent, "日历暂时无法更新");

  await ctx.neos75Update({
    now: nowMs,
    feeds: { calendar: { v: 1, rev: 3, state: "empty", value: null } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(nodes.message.textContent, "未检测到系统日历，可在应用设置中配置订阅链接");

  await ctx.neos75Update({
    now: nowMs,
    feeds: { calendar: { v: 1, rev: 4, state: "ready", value: { days: ["2026-12-13"], items: [] } } },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(nodes.message.textContent, "暂无后续日程");
  assert.match(nodes.days.innerHTML, /2026|13/);

  await ctx.neos75Update({
    now: nowMs,
    feeds: {
      calendar: {
        v: 1,
        rev: 5,
        state: "ready",
        value: {
          days: ["2026-12-13"],
          items: [{ start: nowMs + 10 * 60000, title: "产品评审", place: "3F", minutes: 30 }],
        },
      },
    },
    frame: { active: true, dt_ms: 0, inputs: [] },
  });
  assert.equal(nodes.main.hidden, false);
  assert.equal(nodes.message.hidden, true);
  assert.equal(nodes.event.textContent, "产品评审");
  assert.equal(nodes.countdown.textContent, "10 分钟后");
});
