// Neos75 — window logic. Talks to the service (neos75d) over its localhost API; see
// sdk/src/neos75screen/service/API.md. No framework: the pages are small and the data comes as events.
// The sidebar switches views: the keyboard's pages (keyboard.js), the screen (this file), settings, log.
"use strict";

const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

// Small line icons shared with the keyboard editors.
function icon(path) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  const line = document.createElementNS(ns, "path");
  line.setAttribute("d", path);
  svg.append(line);
  return svg;
}

const MAX_PAGES = 8, STOCK = 6;
const THEMES = [
  { id: "hades",  name: "哈迪斯 · 黑", sub: "电泳黑 · 钴蓝点缀", scheme: "dark" },
  { id: "selene", name: "塞勒涅 · 灰", sub: "阳极枪灰 · 钛银质感", scheme: "dark" },
  { id: "venus",  name: "维纳斯 · 银", sub: "阳极银 · 玫瑰粉点缀", scheme: "light" },
  { id: "athena", name: "雅典娜 · 白", sub: "电泳白 · 香槟金点缀", scheme: "light" },
];
const S = { info: null, base: "", token: "", status: null, widgets: [], pages: [], filter: "all", drawer: null,
            frameVersion: -1, mirrorSrc: "", logs: [], appSettings: null, updateInfo: null, updateProgress: null, fwProbe: null,
            fwJob: null, fwCustomBackupDir: null, fwBannerDismissedVer: 0, fwBannerKey: "", page5Busy: false, view: null,
            diagKey: "", screenOpt: null, screenActKey: "", screenActTipKey: "", screenActItems: [], screenKbProbed: false, lastDeviceState: "",
            blLastNonZero: 80, blDragging: false, blTimer: null, blHasQueued: false, blQueued: null, blInflight: false,
            hwDiag: null, hwDiagTimer: null, hwDiagInflight: false,
            faqQuery: "", faqCat: "all", faqOpenIds: new Set(["zg06"]), faqHighlightId: null,
            /** @type {SystemMediaStatus | null} */
            systemMedia: null,
            /** @type {Record<string, any>} */
            capabilities: {},
            themePref: document.documentElement.dataset.themePref || "hades" };
const VIDEO_EXT_SET = new Set(["mp4", "webm", "mov", "m4v", "mkv", "avi", "ogv"]);
const VIDEO_PATH_RE = /\.(mp4|webm|mov|m4v|mkv|avi|ogv)$/i;
const MEDIA_PATH_RE = /\.(gif|webp|apng|png|mp4|webm|mov|m4v|mkv|avi|ogv|jpg|jpeg|bmp|svg|tif|tiff)$/i;
const HTML_PATH_RE = /\.html?$/i;

// Only pages declaring the standard src/fit/zoom/cx/cy crop editor can preview
// the raw file locally and offer that source for Page 5. A file option alone
// says nothing about how the page composes its HTML.
function mediaEditor(w) {
  if (!w) return "";
  if (w.media_editor === undefined) { // catalogs predating the declaration
    if (w.name === "neos_photo") return "image";
    if (w.name === "neos_media") return "media";
  }
  return w.media_editor === "image" || w.media_editor === "media" ? w.media_editor : "";
}

function isMediaWidget(w) { return !!mediaEditor(w); }

function pickEditorSource(editor) {
  return editor === "media" && window.neos.pickMedia ? window.neos.pickMedia() : window.neos.pickImage();
}

function fileBasename(rawPath) {
  const clean = String(rawPath || "").replace(/\\/g, "/");
  return clean.slice(clean.lastIndexOf("/") + 1) || clean;
}

/**
 * Render a single-line file name keeping the extension visible without cutting the string in DOM.
 * @param {HTMLElement} container
 * @param {string} rawPath
 */
function renderFilename(container, rawPath) {
  const base = fileBasename(rawPath);
  const dot = base.lastIndexOf(".");
  const wrap = el("span", "filename");
  wrap.title = rawPath;
  if (dot > 0 && dot < base.length - 1) {
    wrap.append(el("span", null, base.slice(0, dot)), document.createTextNode(base.slice(dot)));
  } else {
    wrap.append(el("span", null, base));
  }
  container.replaceChildren(wrap);
}

/** @param {DragEvent} e */
function hasExternalFiles(e) {
  const dt = e.dataTransfer;
  return !!(dt && !drag && Array.from(dt.types || []).includes("Files"));
}

/** @param {DragEvent} e */
function extractDroppedPaths(e) {
  const files = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
  const out = [];
  for (const f of files) {
    let p = "";
    if (window.neos && typeof window.neos.getPathForFile === "function") {
      try { p = window.neos.getPathForFile(f) || ""; } catch { p = ""; }
    }
    if (!p && /** @type {any} */ (f).path) p = String(/** @type {any} */ (f).path);
    if (p) out.push(p.replace(/\\/g, "/"));
  }
  return out;
}

const RUNNER = { stopped: ["已停止", ""], starting: ["启动中…", "warn"], running: ["运行中", "ok"], waiting: ["等待设备", "warn"],
                 stopping: ["停止中…", "warn"], error: ["出错", "err"] };
const DEVICE = { idle: ["未占用（已释放给其他程序）", ""], connecting: ["连接中…", "warn"], connected: ["已连接", "ok"],
                 absent: ["未找到键盘屏幕", "err"], error: ["通信异常", "err"] };
const LINK = { bluetooth: "蓝牙", "2.4g": "2.4G 无线", wired: "有线", unknown: "未知连接" };
const GROUP = { neos: "Néos", custom: "我的页面", classic: "经典", extra: "其他文件夹" };
const CATEGORIES = [
  { id: "music",  label: "音乐音频" },
  { id: "clock",  label: "时钟天气" },
  { id: "system", label: "系统与键盘" },
  { id: "focus",  label: "效率状态" },
  { id: "media",  label: "图片视频" },
  { id: "custom", label: "我的页面" },
];
const CATEGORY = Object.fromEntries(CATEGORIES.map(c => [c.id, c.label]));
function widgetCategory(w) {
  if (w && typeof w.category === "string" && CATEGORY[w.category]) return w.category;
  if (w && (w.group === "custom" || w.group === "extra")) return "custom";
  return "focus";
}

// --- colorway themes (Hades / Selene / Venus / Athena / System) ------------------------------------------
const SYSTEM_LIGHT_MQ = window.matchMedia("(prefers-color-scheme: light)");
/** @param {UIStyle} style */
function applyUIStyle(style) {
  document.documentElement.dataset.uiStyle = style;
  for (const radio of $$('input[name="ui-style"]')) radio.checked = radio.value === style;
  // app.json is authoritative. The local copy lets theme-init paint the first frame.
  if (!S.info?.shots) {
    try { localStorage.setItem("neos75-ui-style", style); } catch { /* storage unavailable */ }
  }
}

function resolveTheme(pref) {
  if (THEMES.some(t => t.id === pref)) return pref;
  return SYSTEM_LIGHT_MQ.matches ? "athena" : "hades";
}
function applyTheme(pref, { persist = true } = {}) {
  const valid = pref === "auto" || THEMES.some(t => t.id === pref) ? pref : "hades";
  const resolved = resolveTheme(valid);
  const info = THEMES.find(t => t.id === resolved) || THEMES[0];
  S.themePref = valid;
  document.documentElement.dataset.themePref = valid;
  document.documentElement.dataset.theme = resolved;
  /** @type {HTMLMetaElement | null} */
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.content = valid === "auto" ? "light dark" : info.scheme;
  try {
    if (valid === "auto") localStorage.setItem("neos75-theme", "auto");
    else localStorage.setItem("neos75-theme", valid);
  } catch { /* ignore storage restrictions */ }
  renderThemeControls();
  if (window.neos) {
    if (persist) window.neos.setAppSettings({ theme: valid }).then(s => { if (s) S.appSettings = s; }).catch(() => {});
    else if (window.neos.applyThemeChrome) window.neos.applyThemeChrome(resolved).catch(() => {});
  }
}
function renderThemeControls() {
  const resolved = document.documentElement.dataset.theme || resolveTheme(S.themePref);
  const dots = $("#theme-dots");
  if (dots) {
    dots.replaceChildren(...THEMES.map(t => {
      const b = el("button", `theme-dot${resolved === t.id ? " active" : ""}`);
      b.type = "button";
      b.dataset.themeOpt = t.id;
      b.title = `${t.name}（${t.sub}）`;
      b.setAttribute("aria-label", `${t.name}（${t.sub}）`);
      b.setAttribute("aria-pressed", String(resolved === t.id));
      b.onclick = () => applyTheme(t.id);
      return b;
    }));
  }
  const grid = $("#s-themes");
  if (grid) {
    const sysNow = SYSTEM_LIGHT_MQ.matches ? "雅典娜白" : "哈迪斯黑";
    const items = [...THEMES, { id: "auto", name: "跟随系统", sub: `当前：${sysNow}` }];
    grid.replaceChildren(...items.map(t => {
      const active = S.themePref === t.id;
      const card = el("button", `theme-card${active ? " active" : ""}`);
      card.type = "button";
      card.setAttribute("role", "radio");
      card.setAttribute("aria-checked", String(active));
      const top = el("div", "theme-card-top");
      const sample = el("span", `theme-swatch ${t.id}`);
      sample.setAttribute("aria-hidden", "true");
      sample.append(el("i"), el("i"), el("i"));
      top.append(sample);
      if (active) top.append(icon("M5 12l4 4L19 6"));
      card.append(top, el("div", "theme-card-name", t.name), el("div", "theme-card-sub", t.sub));
      card.onclick = () => applyTheme(t.id);
      return card;
    }));
  }
}

// --- API -------------------------------------------------------------------------------------------------
/** @type {Promise<ServiceInfo | null> | null} */
let serviceRecovering = null;
function defaultView() {
  return (S.info && S.info.shots) ? "screen" : (localStorage.getItem("view") || "keys");
}
/** @param {ServiceInfo} svc */
function attachService(svc) {
  const base = `http://127.0.0.1:${svc.port}`;
  const same = S.base === base && S.token === svc.token && S.events && S.events.readyState !== EventSource.CLOSED;
  if (S.info) S.info.service = svc;
  S.base = base;
  S.token = svc.token;
  if (!S.view) showView(defaultView());
  else if (!same && S.view === "plugins" && typeof pageServices !== "undefined") pageServices.pluginsView(true);
  if (S.view === "screen") ensureScreenBindingData();
  if (!same) {
    if (S.events) S.events.close();
    connectEvents();
  }
  if (!S.widgets.length) loadWidgets().catch(() => {});
}
function recoverService() {
  if (serviceRecovering) return serviceRecovering;
  if (!window.neos || !window.neos.restartService) return Promise.resolve(null);
  const task = window.neos.restartService()
    .then(svc => {
      if (svc) attachService(svc);
      return svc || null;
    })
    .catch(() => null);
  serviceRecovering = task;
  task.finally(() => { if (serviceRecovering === task) serviceRecovering = null; });
  return task;
}
async function api(method, path, body) {
  const send = () => fetch(S.base + path, {
    method,
    headers: { "X-Neos75-Token": S.token, ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!S.base) {
    const recovered = await recoverService();
    if (!recovered) throw new Error("暂时无法连接，请稍后重试或重新打开应用");
  }
  let res;
  try {
    res = await send();
  } catch (err) {
    const recovered = await recoverService();
    if (!recovered) throw new Error("暂时无法连接，请稍后重试或重新打开应用", { cause: err });
    try {
      res = await send();
    } catch (retryErr) {
      throw new Error("暂时无法连接，请稍后重试或重新打开应用", { cause: retryErr });
    }
  }
  if (res.status === 401) {
    const recovered = await recoverService();
    if (recovered) {
      try {
        res = await send();
      } catch (retryErr) {
        throw new Error("暂时无法连接，请稍后重试或重新打开应用", { cause: retryErr });
      }
    }
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
const url = (path, params = {}) => {
  const q = new URLSearchParams({ ...params, token: S.token });
  return `${S.base}${path}?${q}`;
};
const previewUrl = (entry, label = labelOf(0), width = 480) => url("/api/preview", { entry, label, width });

let toastTimer = null;
function toast(message, error = false) {
  const t = $("#toast");
  t.textContent = message;
  t.classList.toggle("err", error);
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), error ? 6000 : 2600);
}
function errMessage(e) { return e instanceof Error ? e.message : String(e); }
async function act(fn, done) {
  try { const r = await fn(); if (done) toast(done); return r; } catch (e) { toast(errMessage(e), true); return null; }
}

// --- selection entries (same encoding as the Python side: readable paths) ---------------------------------
function splitEntry(entry) {
  const i = entry.indexOf("?");
  const name = i < 0 ? entry : entry.slice(0, i);
  const options = {};
  if (i >= 0) for (const [k, v] of new URLSearchParams(entry.slice(i + 1))) options[k] = v;
  return { name, options };
}
function joinEntry(name, options) {
  const enc = s => encodeURIComponent(s).replace(/%3A/gi, ":").replace(/%2F/gi, "/").replace(/%5C/gi, "\\").replace(/%2C/gi, ",");
  const parts = Object.entries(options).filter(([, v]) => v !== "" && v != null).map(([k, v]) => `${enc(k)}=${enc(v)}`);
  return parts.length ? `${name}?${parts.join("&")}` : name;
}
const widget = name => S.widgets.find(w => w.name === name);
const labelOf = i => `Page ${(S.pages[0]?.position ?? STOCK + 1) + i}`;

// --- official artwork ------------------------------------------------------------------------------------
const artUrl = file => S.info?.art ? `${S.info.art}/${encodeURIComponent(file)}` : null;
const ART_SIZES = { "page2_bg.jpg": [480, 360], "sg25.jpg": [238, 140], "page5_bg.jpg": [82, 321] };
function applyArt(root = document) {
  for (const node of root.querySelectorAll(".art[data-art]")) {
    if (!(node instanceof HTMLElement)) continue;
    const src = artUrl(node.dataset.art);
    if (!src) continue;
    const [x, y, w, h] = node.dataset.crop.split(",").map(Number);
    const scale = node.dataset.size ? Number(node.dataset.size) / w : 1;
    const [iw, ih] = ART_SIZES[node.dataset.art] || [480, 360];
    Object.assign(node.style, { backgroundImage: `url("${src}")`, width: `${w * scale}px`, height: `${h * scale}px`,
      backgroundSize: `${iw * scale}px ${ih * scale}px`, backgroundPosition: `${-x * scale}px ${-y * scale}px` });
    node.classList.add("loaded");
  }
}

// --- thumbnails ------------------------------------------------------------------------------------------
function thumb(src, alt = "") {
  const box = el("div", "thumb");
  const img = el("img");
  img.alt = alt;
  img.decoding = "async";
  img.dataset.preview = "1";
  img.draggable = false;
  const loading = el("div", "loading");
  img.onload = () => img.classList.add("ready");
  img.onerror = () => { img.classList.add("ready", "failed"); img.style.display = "none"; loading.classList.add("done");
                        box.appendChild(el("div", "err", "预览失败（详见日志）")); };
  img.src = src;
  box.append(img, loading);
  return box;
}

// --- status (left column) --------------------------------------------------------------------------------
function setState(node, [text, cls]) {
  node.textContent = text;
  node.className = `state ${cls}`;
}
function runDiagAction(actItem) {
  if (!actItem) return;
  switch (actItem.action) {
    case "firmware": showView("firmware"); break;
    case "log": showView("log"); break;
    case "settings": showView("settings"); break;
    case "faq": openFaq(actItem.faqId || "zg06"); break;
    case "copy_diag": copyDiagnosticReport(); break;
    case "restart": act(() => api("POST", "/api/runner/restart")).then(reloadStatus); break;
    case "start": act(() => api("POST", "/api/runner/start")).then(reloadStatus); break;
  }
}

async function copyDiagnosticReport() {
  if (!S.logs.length && S.base && S.token) {
    const fresh = await api("GET", "/api/log").catch(() => null);
    if (Array.isArray(fresh)) S.logs = fresh;
  }
  const text = buildDiagnosticReport({
    info: S.info,
    appSettings: S.appSettings,
    status: S.status,
    logs: S.logs,
    kbState: typeof KB !== "undefined" ? KB.state : null,
    kbError: typeof KB !== "undefined" ? KB.error : null,
    platform: window.neos && window.neos.platform ? window.neos.platform : "",
  });
  try {
    if (window.neos && typeof window.neos.copyText === "function") {
      const res = await window.neos.copyText(text);
      if (res && !res.ok) throw new Error(res.error || "复制失败");
    } else if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      throw new Error("当前环境不支持剪贴板写入");
    }
    toast("已复制诊断信息，可直接粘贴反馈排查");
  } catch (e) {
    toast(`复制诊断信息失败：${errMessage(e)}`, true);
  }
}

/** @param {ScreenDiagnosis | null} diag */
function renderScreenDiag(diag) {
  const box = $("#screen-diag");
  if (!box) return;
  const key = diag ? `${diag.code}|${diag.severity}|${diag.model || ""}|${diag.rawError || ""}` : "";
  if (key === S.diagKey) return;
  S.diagKey = key;
  if (!diag) {
    box.className = "diag-card hidden";
    box.removeAttribute("role");
    box.removeAttribute("aria-live");
    box.replaceChildren();
    return;
  }
  box.className = `diag-card ${diag.severity}`;
  if (diag.severity === "err") {
    box.setAttribute("role", "alert");
    box.removeAttribute("aria-live");
  } else {
    box.setAttribute("role", "status");
    box.setAttribute("aria-live", "polite");
  }
  const head = el("div", "diag-head");
  head.append(el("span", "diag-badge", diag.badge), el("span", "diag-title", diag.title));
  const summary = el("p", "diag-summary", diag.summary);
  const parts = [head, summary];
  if (diag.steps && diag.steps.length) {
    const ol = el("ol", "diag-steps");
    for (const step of diag.steps) ol.append(el("li", null, step));
    parts.push(ol);
  }
  if (diag.actions && diag.actions.length) {
    const acts = el("div", "diag-actions");
    for (const item of diag.actions) {
      const btn = el("button", `pill${item.primary ? " primary" : ""}`, item.label);
      btn.type = "button";
      if (item.id) btn.id = item.id;
      btn.addEventListener("click", () => runDiagAction(item));
      acts.append(btn);
    }
    parts.push(acts);
  }
  if (diag.rawError) {
    const det = el("details", "diag-tech");
    det.append(el("summary", null, "查看技术详情"));
    const pre = el("pre", "diag-raw");
    pre.setAttribute("role", "region");
    pre.setAttribute("aria-label", "技术错误详情");
    pre.tabIndex = 0;
    const code = el("code", null, `[${diag.code}]${diag.model ? ` model=${diag.model} ` : " "}${diag.rawError}`);
    code.lang = "en";
    pre.append(code);
    det.append(pre);
    parts.push(det);
  }
  box.replaceChildren(...parts);
}

function renderStatus() {
  const s = S.status;
  if (!s) return;
  const r = s.runner, d = s.device, k = s.keyboard || {};
  const sim = !!s.service.fake;
  const diag = diagnoseScreenIssue(s);
  const stockScreen = isStockScreenStatus(s);
  const span = el("span"); setState(span, RUNNER[r.state] || [r.state, ""]);
  const runnerHint = diag ? diag.shortStatus : r.error;
  $("#f-runner").replaceChildren(span);
  $("#f-runner").title = runnerHint || "";
  const dev = el("span");
  setState(dev, stockScreen ? ["已连接（原厂固件）", "warn"] : (DEVICE[d.state] || [d.state, ""]));
  $("#f-device").replaceChildren(dev, d.fake ? el("span", "sim-text", "  模拟设备（不是真实键盘）")
                                            : el("span", "dim", d.model ? `  型号 ${d.model}` : ""));
  $("#f-fps").textContent = r.state === "running" ? `${r.fps.toFixed(1)} fps · 已发送 ${r.frames} 帧` : "—";
  $("#sim-badge").classList.toggle("hidden", !sim);
  document.title = sim ? "Neos75（模拟设备）" : "Neos75";
  const kb = $("#f-keyboard");
  kb.classList.toggle("sim-text", sim);
  if (sim) kb.textContent = k.reported ? `模拟值 ${k.battery}%（不是你的键盘）` : "无（模拟设备，未连接键盘）";
  else kb.textContent = k.reported ? `电量 ${k.battery}%${k.charging ? " · 充电中" : ""} · ${LINK[k.connection] || ""}`
                                   : (d.state === "connected" && !stockScreen ? "键盘还没有上报状态" : "—");

  const active = ["starting", "running", "waiting"].includes(r.state);
  const fwBusy = !!(S.fwJob && S.fwJob.active);
  const run = $("#btn-run");
  run.querySelector("span").textContent = active ? "停止显示" : "开始显示";
  run.querySelector("path").setAttribute("d", active ? "M6 6h12v12H6z" : "M6 4v16l13-8z");
  run.classList.toggle("primary", !active);
  run.disabled = fwBusy;
  run.title = fwBusy ? "请等待屏幕固件任务完成后再操作显示" : "";
  $("#btn-restart").disabled = !active || fwBusy;
  renderStockCycle();
  const pcKnob = !sim && r.state === "running" && (r.skip_stock_pages || d.capabilities?.test_knob);
  $("#knob-sim").classList.toggle("hidden", !(sim || pcKnob));
  $("#knob-press").classList.toggle("hidden", !sim);

  const running = r.state === "running";
  const page = running && r.visible !== false && S.pages[r.page_index];
  const target = r.standby?.page;
  const temporary = target ? (widget(target)?.title || target) + (r.standby.state === "focus" ? " · 快捷指令" : " · 屏保") :
    {aquarium:"赛博鱼缸 · 屏保", rain:"字符雨 · 屏保", clock:"时钟 · 屏保",
    hifi_clock:"Hi-Fi 时钟 · 屏保", off:"已自动息屏", mask:"已锁定", manual:"已手动息屏"}[r.standby?.state];
  $("#mirror-title").textContent = page ? temporary || page.title : running && r.visible === false ? "原厂页面" : "实时预览";
  standbyPanel.updateStatus();
  $("#sb-page").textContent = page ? page.label : "";

  // the sidebar's little screen
  const shownLabel = r.state === "running" ? (r.visible === false ? "原厂页" : r.label || "运行中") : null;
  $("#nav-screen-text").textContent = shownLabel || (stockScreen ? "原厂固件" : (RUNNER[r.state] || [r.state])[0]);
  $("#nav-screen-dot").className = `nav-dot${r.state === "running" ? " on" : (r.state === "error" || (diag && diag.severity === "err")) ? " err" : ""}`;
  $("#nav-mirror").style.opacity = r.state === "running" && r.frames ? (r.visible === false ? ".35" : "1") : "0";
  if ($("#page5-dialog")?.open) syncPage5Layout();
  renderTitleStatus();

  // the mirror
  const idle = $("#mirror-idle");
  const img = $("#mirror-img");
  if (r.state !== "running" || !r.frames) {
    idle.classList.remove("hidden");
    $("#mirror-idle-text").textContent = r.state === "running"
      ? "正在载入页面…"
      : diag ? diag.idleText
      : ({ starting: "启动中…", waiting: r.error || "等待设备…", stopping: "停止中…" }[r.state] || "未在显示 · 点“开始显示”");
    img.style.opacity = r.frames ? ".25" : "0";
  } else {
    idle.classList.add("hidden");
    img.style.opacity = r.visible === false ? ".35" : "1";
  }
  highlightCurrent();
  const prevDevState = S.lastDeviceState;
  S.lastDeviceState = d.state || "";
  if (d.state === "connected" && prevDevState && prevDevState !== "connected"
      && typeof KB !== "undefined" && !KB.state && !KB.loading) {
    S.screenKbProbed = false;
    if (S.view === "screen") ensureScreenBindingData();
  }
  renderScreenBrightness();
  renderScreenDetails();
  if (S.view === "settings") renderTransferMode();
  renderScreenActions();
  renderScreenOptions();
  renderScreenDiag(diag);
  renderFirmwareUpgradeChrome();
  if (S.view === "faq") renderFaqLiveBanner(diag);
  if (S.view === "firmware") renderFirmwareView();
}

/**
 * Sync visual fill progress and accessible valuetext for the native live brightness slider.
 * @param {HTMLInputElement} slider
 * @param {number} percent
 * @param {{ override?: boolean }} [opts]
 */
function syncBrightnessSlider(slider, percent, opts = {}) {
  const v = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
  const override = !!opts.override;
  slider.value = String(v);
  slider.style.setProperty("--attr-min", slider.min || "0");
  slider.style.setProperty("--attr-max", slider.max || "100");
  slider.style.setProperty("--control-value", String(v));
  const text = v === 0 ? "0%（已息屏）" : (override ? `${v}%` : `${v}%（原厂）`);
  slider.setAttribute("aria-valuetext", text);
  const valEl = $("#screen-bl-val");
  if (valEl) valEl.textContent = `${v}%`;
  const offBtn = $("#screen-bl-off");
  if (offBtn) {
    offBtn.textContent = v === 0 ? "亮屏" : "息屏";
    offBtn.classList.toggle("active", v === 0);
  }
  const resetBtn = $("#screen-bl-reset");
  if (resetBtn) resetBtn.classList.toggle("hidden", !override);
}

function renderScreenBrightness() {
  const bar = $("#screen-brightness");
  const slider = /** @type {HTMLInputElement | null} */ ($("#screen-bl-slider"));
  if (!bar || !slider) return;
  const s = S.status;
  const r = s && s.runner;
  const d = s && s.device;
  const caps = (d && d.capabilities) || {};
  const supported = !!(r && r.state === "running" && caps.live_backlight);
  bar.classList.toggle("hidden", !supported);
  if (!supported) {
    S.blDragging = false;
    return;
  }
  const onStock = r.visible === false;
  bar.classList.toggle("stock-paused", onStock);
  bar.title = onStock ? "切回自定义页（Page 7–14）后可实时调光" : "";
  const offBtn = /** @type {HTMLButtonElement | null} */ ($("#screen-bl-off"));
  const resetBtn = /** @type {HTMLButtonElement | null} */ ($("#screen-bl-reset"));
  slider.disabled = onStock;
  if (offBtn) offBtn.disabled = onStock;
  if (resetBtn) resetBtn.disabled = onStock;
  const bl = d.backlight || {};
  const pct = typeof bl.percent === "number" ? bl.percent : (typeof bl.stock_percent === "number" ? bl.stock_percent : 80);
  const override = !!bl.override;
  if (pct > 0) S.blLastNonZero = pct;
  if (!S.blDragging) syncBrightnessSlider(slider, pct, { override });
}

async function flushBacklight(percent) {
  if (S.blInflight) {
    S.blHasQueued = true;
    S.blQueued = percent;
    return;
  }
  S.blInflight = true;
  try {
    const body = percent === null ? { restore: true } : { percent };
    const res = await api("PUT", "/api/screen/backlight", body);
    if (S.status && S.status.device && res && typeof res.percent === "number") {
      S.status.device.backlight = {
        percent: res.percent,
        override: !!res.override,
        stock_percent: res.stock_percent ?? S.status.device.backlight?.stock_percent ?? (res.override ? undefined : res.percent),
      };
      if (res.percent > 0) S.blLastNonZero = res.percent;
      if (!S.blDragging) renderScreenBrightness();
    }
  } catch (e) {
    if (!S.blDragging) toast(`调节亮度失败：${errMessage(e)}`, true);
  } finally {
    S.blInflight = false;
    if (S.blHasQueued) {
      const next = S.blQueued;
      S.blHasQueued = false;
      S.blQueued = null;
      void flushBacklight(next);
    }
  }
}

function scheduleBacklight(percent) {
  if (S.blTimer) {
    S.blHasQueued = true;
    S.blQueued = percent;
    return;
  }
  void flushBacklight(percent);
  S.blTimer = setTimeout(() => {
    S.blTimer = null;
    if (S.blHasQueued && !S.blInflight) {
      const next = S.blQueued;
      S.blHasQueued = false;
      S.blQueued = null;
      void flushBacklight(next);
    }
  }, 55);
}

function renderScreenDetails() {
  const s = S.status;
  const r = s && s.runner;
  const d = s && s.device;
  const caps = (d && d.capabilities) || {};
  const showDiagnostics = !!(r && r.state === "running" && caps.hw_diag);
  for (const node of $$(".v5-diag-row")) node.classList.toggle("hidden", !showDiagnostics);
  if (!showDiagnostics) {
    S.hwDiag = null;
    syncScreenDiagPolling();
    return;
  }
  const transEl = $("#f-transport");
  if (transEl) {
    const tags = [];
    const version = caps.patch_version ? `V${caps.patch_version} ` : "";
    if (caps.direct_fb) tags.push(`${version}直驱双缓冲`);
    else if (caps.patch_version) tags.push(`第 ${caps.patch_version} 版`);
    if (caps.dual_hid && d.dual_hid) tags.push(d.dual_hid.active ? "双通道 HID" : "常规 HID");
    if (caps.batch_region) tags.push("批量局部");
    if (caps.solid_fill) tags.push("硬件填充");
    transEl.textContent = tags.join(" · ");
  }
  const hwEl = $("#f-hwdiag");
  if (hwEl) {
    const dg = S.hwDiag;
    if (dg) {
      const slots = caps.rx_ring_slots || 64;
      hwEl.textContent = `翻转 ${dg.flips ?? 0} · DMA2D ${dg.dma2d_ops ?? 0} · 队列峰值 ${dg.ring_peak ?? 0}/${slots} · 丢包 ${dg.overflow_count ?? 0}`;
      hwEl.classList.toggle("sim-text", (dg.overflow_count || 0) > 0);
    } else {
      hwEl.textContent = "读取中…";
      hwEl.classList.remove("sim-text");
    }
  }
  syncScreenDiagPolling();
}

async function fetchScreenDiag() {
  if (S.hwDiagInflight) return;
  const det = /** @type {HTMLDetailsElement | null} */ ($("#screen-details"));
  const s = S.status;
  if (!det || !det.open || S.view !== "screen" || !s || s.runner.state !== "running" || !s.device?.capabilities?.hw_diag) return;
  S.hwDiagInflight = true;
  try {
    const dg = await api("GET", "/api/screen/diag");
    S.hwDiag = dg;
    if (S.status && S.status.device && typeof dg.backlight_percent === "number") {
      S.status.device.backlight = {
        percent: dg.backlight_percent,
        override: !!dg.backlight_override,
        stock_percent: dg.stock_backlight_percent,
      };
      renderScreenBrightness();
    }
    renderScreenDetails();
  } catch {
    // Non-fatal: diag polling retries while <details> stays open.
  } finally {
    S.hwDiagInflight = false;
  }
}

function syncScreenDiagPolling() {
  const det = /** @type {HTMLDetailsElement | null} */ ($("#screen-details"));
  const s = S.status;
  const shouldPoll = !!(det && det.open && S.view === "screen" && s && s.runner.state === "running" && s.device?.capabilities?.hw_diag);
  if (!shouldPoll) {
    if (S.hwDiagTimer) { clearInterval(S.hwDiagTimer); S.hwDiagTimer = null; }
    return;
  }
  if (!S.hwDiagTimer) {
    void fetchScreenDiag();
    S.hwDiagTimer = setInterval(() => { void fetchScreenDiag(); }, 2000);
  }
}

function jumpToFirmwareUpgrade() {
  showView("firmware");
  requestAnimationFrame(() => {
    const btn = $("#fw-btn-patch");
    if (btn && !btn.disabled) btn.focus();
  });
}

function renderFirmwareUpgradeChrome() {
  const st = S.status;
  const fwUp = typeof getFirmwareUpgradeInfo === "function"
    ? getFirmwareUpgradeInfo(st, S.fwProbe, S.info)
    : null;
  const stockScreen = !!(st && !S.fwProbe?.dfu_present && isStockScreenStatus(st));
  const fwBusy = !!(S.fwJob && S.fwJob.active);
  const onFwView = S.view === "firmware";
  const bannerDismissed = !!(fwUp && S.fwBannerDismissedVer === fwUp.latestVersion);
  const showBanner = !!fwUp && !fwBusy && !onFwView && !bannerDismissed;

  // Titlebar pill never duplicates an already visible global banner or the firmware view itself.
  const tbBtn = $("#tb-fw-update"), tbTxt = $("#tb-fw-update-text");
  if (tbBtn && tbTxt) {
    const showTb = !onFwView && (
      fwBusy
      || (!!fwUp && bannerDismissed)
      || (stockScreen && S.view !== "screen")
    );
    tbBtn.classList.toggle("hidden", !showTb);
    if (fwBusy) {
      tbTxt.textContent = S.fwJob.mode === "verify" ? "正在验证显示…" : S.fwJob.mode === "restore" ? "正在恢复固件…" : "正在升级固件…";
      tbBtn.title = "点击返回查看屏幕固件进度";
    } else if (fwUp) {
      tbTxt.textContent = fwUp.reason === "version"
        ? `屏幕固件第 ${fwUp.latestVersion} 版`
        : (fwUp.reason === "base" ? "官方新基线可用" : "屏幕固件有更新");
      tbBtn.title = fwUp.reason === "base"
        ? "检测到新版官方屏幕基线固件，点击前往无缝升级"
        : fwUp.reason === "flags" ? "更新当前版本的屏幕固件"
          : `当前第 ${fwUp.currentVersion} 版，点击前往升级至第 ${fwUp.latestVersion} 版`;
    } else if (stockScreen) {
      tbTxt.textContent = "启用实时屏幕";
      tbBtn.title = "当前为原厂固件，点击前往启用实时屏幕";
    }
  }

  const navBadge = $("#nav-fw-badge");
  if (navBadge) {
    if (fwBusy) {
      navBadge.className = "nav-badge fw-priority";
      navBadge.textContent = S.fwJob.mode === "verify" ? "验证中" : S.fwJob.mode === "restore" ? "恢复中" : "升级中";
    } else if (fwUp) {
      navBadge.className = "nav-badge fw-priority";
      navBadge.textContent = "更新";
    } else if (stockScreen) {
      navBadge.className = "nav-badge fw-stock";
      navBadge.textContent = "可启用";
    } else {
      navBadge.className = "nav-badge fw-priority hidden";
    }
  }

  const banner = $("#fw-global-banner");
  if (banner) {
    banner.classList.toggle("hidden", !showBanner);
    if (showBanner && fwUp) {
      const key = `${fwUp.currentVersion}|${fwUp.latestVersion}|${fwUp.reason}|${fwUp.currentFlags2}|${fwUp.targetBuild || ""}`;
      if (key !== S.fwBannerKey) {
        S.fwBannerKey = key;
        const title = $("#fw-banner-title"), desc = $("#fw-banner-desc"), cta = $("#fw-banner-cta");
        if (title) title.textContent = firmwareUpgradeTitle(fwUp);
        if (desc) desc.textContent = fwUp.targetBuild
          ? "可同步更新官方固件和实时补丁，写入前会再次确认。"
          : fwUp.reason === "flags" && ((fwUp.currentFlags2 ?? 0) & 0x400)
            ? "当前固件与正式版功能不一致，可更新到内置版本。"
            : "在兼容设备上，双通道 HID 可加快实时画面传输。升级时保留原厂备份。";
        if (cta) cta.textContent = fwUp.reason === "flags" ? "前往更新" : "前往升级";
      }
    } else if (!fwUp) {
      S.fwBannerKey = "";
    }
  }
}

function renderTitleStatus() {
  const s = S.status, k = (s && s.keyboard) || {};
  const sim = !!(s && s.service.fake);
  const items = [];
  const kb = typeof KB !== "undefined" ? KB.state : null;
  const link = LINK[keyboardConnection()];
  const bat = kb && kb.battery ? kb.battery : k.reported && !sim ? { percent: k.battery, charging: k.charging } : null;
  if (link && !sim) items.push(el("span", "tb-pill linked", link));
  if (bat && !sim) {
    const p = el("span", `tb-pill battery${bat.charging ? " charging" : ""}`);
    const gauge = el("i"); const fill = el("b"); fill.style.width = `${Math.max(4, bat.percent)}%`; gauge.append(fill);
    p.append(gauge, document.createTextNode(`${bat.percent}%${bat.charging ? " 充电中" : ""}`));
    items.push(p);
  }
  if (!items.length) {
    const loadingKb = typeof KB !== "undefined" && !!KB.loading;
    const checked = !!s || (typeof KB !== "undefined" && !!KB.error);
    if (checked && !loadingKb && !sim) items.push(el("span", "tb-pill dim", "键盘未连接"));
  }
  $("#tb-status").replaceChildren(...items);
}

function keyboardConnection() {
  const kb = typeof KB !== "undefined" ? KB.state : null;
  const k = S.status?.keyboard;
  return kb ? kb.connection : k?.reported ? k.connection : null;
}

function refreshMirror(version) {
  // one image in flight; a newer frame announced meanwhile is fetched when it arrives
  if (version == null || version === S.frameVersion) return;
  S.frameWanted = version;
  if (document.hidden && !(S.info && S.info.shots)) return;
  if (S.mirrorLoading) return;
  // only the sidebar's little screen is visible outside the screen view: 2 updates a second are enough there
  const wait = (S.mirrorAt || 0) + (S.view === "screen" ? 0 : 500) - Date.now();
  if (wait > 0) {
    if (!S.mirrorTimer) S.mirrorTimer = setTimeout(() => { S.mirrorTimer = null; refreshMirror(S.frameWanted); }, wait);
    return;
  }
  S.mirrorAt = Date.now();
  S.frameVersion = version;
  S.mirrorLoading = true;
  const next = new Image();
  const done = () => {
    S.mirrorLoading = false;
    if (S.frameWanted !== S.frameVersion) refreshMirror(S.frameWanted);
  };
  next.onload = () => {
    if (version !== S.frameVersion) { done(); return; }
    S.mirrorSrc = next.src;
    $("#mirror-img").src = next.src;
    $("#nav-mirror").src = next.src;
    const kbLcd = $("#kb-lcd-img");
    if (kbLcd) { kbLcd.src = next.src; kbLcd.classList.remove("hidden"); }
    done();
  };
  next.onerror = done;
  next.src = url("/api/screen.jpg", { v: version });
}

async function reloadStatus() {
  const s = await api("GET", "/api/status").catch(() => null);
  if (!s) return;
  S.status = s;
  renderMacPermissions();
  if (JSON.stringify(s.pages) !== JSON.stringify(S.pages)) { S.pages = s.pages; renderCycle(); renderLibrary(); }
  renderStatus();
}

// --- knob cycle ------------------------------------------------------------------------------------------
let savingStockCycle = false;
function renderStockCycle() {
  const toggle = $("#skip-stock-pages");
  if (!toggle || !S.status) return;
  const { settings, device } = S.status;
  const unsupported = device.state === "connected" && device.capabilities?.knob_takeover === false;
  if (!savingStockCycle) toggle.checked = !!settings.skip_stock_pages;
  toggle.disabled = savingStockCycle || !!S.fwJob?.active || typeof settings.skip_stock_pages !== "boolean"
    || (unsupported && !toggle.checked);
  toggle.closest("label").title = unsupported ? "当前屏幕固件不支持跳过原厂页"
    : "实时显示时只在所选页面间循环，停止显示后恢复原厂页";
  $(".stock-strip").classList.toggle("skipped", toggle.checked && !unsupported);
  $("#stock-warning").hidden = !unsupported;
}

function renderCycle() {
  const previousScroll = $(".user-grid")?.scrollTop || 0;
  const thumbs = $(".stock-thumbs");
  thumbs.replaceChildren();
  for (let n = 1; n <= STOCK; n++) {
    const isPage5 = n === 5;
    const mini = el(isPage5 ? "button" : "div", isPage5 ? "stock-mini stock-page5" : "stock-mini");
    if (isPage5) {
      mini.type = "button";
      mini.title = "点击或拖入图片 / 动图 / 视频，持久保存到原厂 Page 5（离线流畅播放）";
      mini.onclick = () => openPage5Dialog();
      mini.addEventListener("dragover", e => {
        if (!hasExternalFiles(e)) return;
        e.preventDefault();
        e.stopPropagation();
        mini.classList.add("file-drop-active");
      });
      mini.addEventListener("dragleave", () => mini.classList.remove("file-drop-active"));
      mini.addEventListener("drop", e => {
        if (!hasExternalFiles(e)) return;
        e.preventDefault();
        e.stopPropagation();
        mini.classList.remove("file-drop-active");
        clearDrop();
        const mediaFile = extractDroppedPaths(e).find(p => MEDIA_PATH_RE.test(p));
        if (!mediaFile) { toast("Page 5 仅支持图片、动图或视频文件", true); return; }
        openPage5Dialog({ path: mediaFile });
      });
    }
    const src = artUrl(`page${n}_bg.jpg`);
    if (src) { const img = el("img"); img.src = src; img.draggable = false; mini.append(img); }
    mini.append(el("span", null, String(n)));
    if (isPage5) mini.append(el("b", null, "离线"));
    thumbs.append(mini);
  }

  const grid = el("div", "user-grid");
  const previews = new Map($$("#cycle .thumb img:not(.failed)").map(img => [img.src, img.parentElement]));
  S.pages.forEach((p, i) => {
    const slot = el("div", "slot user");
    slot.dataset.index = i;
    slot.draggable = true;
    const grip = el("span", "grip");
    grip.title = "拖动排序";
    const edit = el("button", "slot-edit");
    edit.title = "编辑页面";
    edit.setAttribute("aria-label", `编辑 ${p.label} ${p.title}`);
    edit.onclick = () => openDrawer({ mode: "edit", index: i });
    const src = previewUrl(p.entry, p.label, 240);
    const box = previews.get(src) || thumb(src);
    const meta = el("div", "meta");
    const sub = el("div", "slot-sub", p.label);
    const name = el("div", "name");
    if (isMediaWidget(widget(p.name)) && p.options?.src) {
      renderFilename(name, p.options.src);
    } else {
      name.textContent = p.known ? p.title : `${p.name}（找不到）`;
      const vLabel = p.variant_label || (() => {
        const w = widget(p.name);
        const idx = w ? activeVariantIndex(p.options || {}, w) : -1;
        return idx >= 0 ? w.variants[idx].label : null;
      })();
      if (vLabel) sub.append(el("span", null, vLabel));
      else if (Object.keys(p.options).length) sub.append(el("span", null, "已设置"));
    }
    meta.append(name, sub);
    const editLabel = el("span", "slot-label", "编辑");
    editLabel.append(icon("m9 6 6 6-6 6"));
    edit.append(box, meta, el("span", "now", "显示中"), editLabel);
    const tools = el("div", "tools");
    for (const offset of [-1, 1]) {
      const move = el("button", "move-page");
      move.title = offset < 0 ? "上移" : "下移";
      move.setAttribute("aria-label", `${move.title} ${p.title}`);
      move.append(icon(offset < 0 ? "m6 14 6-6 6 6" : "m6 10 6 6 6-6"));
      move.disabled = i + offset < 0 || i + offset >= S.pages.length;
      move.onclick = () => movePage(i, i + offset);
      tools.append(move);
    }
    slot.append(grip, edit, tools);
    dragSource(slot, "index", i);
    dropTarget(slot, i);
    grid.append(slot);
  });
  $("#cycle").replaceChildren(grid);
  grid.scrollTop = previousScroll;
  $("#cycle-count").textContent = `${S.pages.length} / ${MAX_PAGES}`;
  highlightCurrent();
  renderScreenActions();
  renderScreenOptions();
  renderMacScreenHint();
}

async function movePage(from, to) {
  if (to === from || to < 0 || to >= S.pages.length) return;
  const pages = await setPagesFrom(api("POST", "/api/pages/move", { from, to }));
  if (pages) {
    const row = $(`.slot[data-index="${to}"]`);
    row?.querySelector(".slot-edit")?.focus({ preventScroll: true });
    row?.scrollIntoView({ block: "nearest" });
  }
}

function optionDefault(opt) {
  if (!opt) return "";
  if (opt.type === "bool") {
    const on = String(opt.on ?? "1"), off = String(opt.off ?? "");
    if (on === "") return on;
    if (off === "") return off;
    return opt.default ? on : off;
  }
  if (opt.default != null) return String(opt.default);
  if (opt.type === "select" && Array.isArray(opt.choices) && opt.choices.length) return String(opt.choices[0][0]);
  return "";
}

// An empty query value is omitted by joinEntry, so it has the same effect as the default.
function optionValue(opt, value) {
  return value == null || value === "" ? optionDefault(opt) : String(value);
}

function activeVariantIndex(options, w) {
  const variants = w && Array.isArray(w.variants) ? w.variants : [];
  if (variants.length < 2) return -1;
  const optMap = new Map((w.options || []).map(o => [o.key, o]));
  return variants.findIndex(v => {
    const vopts = v && v.options ? Object.entries(v.options) : [];
    if (!vopts.length) return false;
    return vopts.every(([k, expected]) => {
      const opt = optMap.get(k);
      return optionValue(opt, options[k]) === optionValue(opt, expected);
    });
  });
}

function applyVariantOptions(options, variant, w) {
  const merged = { ...(options || {}) };
  const optMap = new Map(((w && w.options) || []).map(o => [o.key, o]));
  for (const [k, raw] of Object.entries((variant && variant.options) || {})) {
    const val = raw == null ? "" : String(raw);
    const defVal = optionDefault(optMap.get(k));
    if (val === defVal || val === "") delete merged[k];
    else merged[k] = val;
  }
  return merged;
}

function setOptionValue(options, opt, value) {
  const next = value == null ? "" : String(value);
  if (opt.key === "src" && next !== (options.src || "")) {
    delete options.zoom;
    delete options.cx;
    delete options.cy;
  }
  const isChoice = opt.type === "bool" || opt.type === "select";
  if (next === "" || (isChoice && next === optionDefault(opt))) delete options[opt.key];
  else options[opt.key] = next;
}

function buildOptionRows({ options, values, idPrefix, editor = "", inline = false, onChange }) {
  const list = Array.isArray(options) ? options : [];
  /** @type {Map<string, { opt: any, sync: (val: any, cfg?: { skipFocused?: boolean }) => void }>} */
  const controls = new Map();
  const rows = list.map((opt, idx) => {
    const labelText = opt.label || opt.key;
    const prevIsNum = idx > 0 && list[idx - 1].type === "number";
    const nextIsNum = idx + 1 < list.length && list[idx + 1].type === "number";
    const isPairedNumber = inline && opt.type === "number" && (prevIsNum || nextIsNum);
    const shortLabel = [...labelText].length <= 6;

    const row = el("div", "opt");
    const isSegmented = opt.type === "select" && (!Array.isArray(opt.choices) || opt.choices.length <= 5);
    const lbl = /** @type {HTMLLabelElement} */ (el(isSegmented ? "span" : "label", "lbl", labelText));
    row.append(lbl);

    const value = values ? values[opt.key] : undefined;
    const emit = (val, meta) => onChange(opt, val, meta);

    if (opt.type === "bool") {
      row.classList.add("opt-bool");
      const sw = el("label", "switch");
      const input = /** @type {HTMLInputElement} */ (el("input"));
      input.type = "checkbox";
      input.name = opt.key;
      input.id = idPrefix + opt.key;
      input.setAttribute("role", "switch");
      lbl.htmlFor = input.id;
      const sync = val => {
        input.checked = optionValue(opt, val) === String(opt.on ?? "1");
      };
      sync(value);
      input.onchange = () => emit(input.checked ? (opt.on ?? "1") : (opt.off ?? ""), { immediate: true });
      sw.append(input, el("i"));
      row.append(sw);
      controls.set(opt.key, { opt, sync });
    } else if (opt.type === "select") {
      const choices = Array.isArray(opt.choices) ? opt.choices : [];
      if (!isSegmented) {
        if (inline && shortLabel) row.classList.add("opt-inline");
        const select = /** @type {HTMLSelectElement} */ (el("select", "field"));
        select.name = opt.key;
        select.id = idPrefix + opt.key;
        lbl.htmlFor = select.id;
        for (const [v, text] of choices) {
          const o = /** @type {HTMLOptionElement} */ (el("option", null, text));
          o.value = String(v);
          select.append(o);
        }
        const sync = (val, cfg) => {
          if (cfg?.skipFocused && document.activeElement === select) return;
          select.value = optionValue(opt, val);
        };
        sync(value);
        select.onchange = () => emit(select.value, { immediate: true });
        row.append(select);
        controls.set(opt.key, { opt, sync });
      } else {
        if (inline && shortLabel) row.classList.add("opt-inline");
        const labelId = idPrefix + opt.key + "-lbl";
        lbl.id = labelId;
        const seg = el("div", "seg");
        seg.setAttribute("role", "group");
        seg.setAttribute("aria-labelledby", labelId);
        /** @type {Array<{ val: string, btn: HTMLButtonElement }>} */
        const buttons = [];
        const sync = val => {
          const current = optionValue(opt, val);
          for (const item of buttons) {
            const selected = item.val === current;
            item.btn.classList.toggle("active", selected);
            item.btn.setAttribute("aria-pressed", String(selected));
          }
        };
        for (const [v, text] of choices) {
          const b = /** @type {HTMLButtonElement} */ (el("button", "pill", text));
          b.type = "button";
          b.onclick = () => {
            sync(v);
            emit(v, { immediate: true });
          };
          seg.append(b);
          buttons.push({ val: String(v), btn: b });
        }
        sync(value);
        row.append(seg);
        controls.set(opt.key, { opt, sync });
      }
    } else if (opt.type === "file") {
      const r = el("div", "file-row");
      const input = /** @type {HTMLInputElement} */ (el("input", "field"));
      input.name = opt.key;
      input.id = idPrefix + opt.key;
      input.spellcheck = false;
      input.placeholder = "未选择";
      lbl.htmlFor = input.id;
      const sync = (val, cfg) => {
        if (cfg?.skipFocused && document.activeElement === input) return;
        const text = val || "";
        input.value = text;
        input.title = text;
        if (text) requestAnimationFrame(() => { input.scrollLeft = input.scrollWidth; });
      };
      sync(value);
      input.onchange = () => {
        const v = input.value.trim();
        input.title = v;
        emit(v, { immediate: true });
      };
      input.onkeydown = e => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          const v = input.value.trim();
          input.title = v;
          emit(v, { immediate: true });
        }
      };
      const pick = /** @type {HTMLButtonElement} */ (el("button", "pill", "选择…"));
      pick.type = "button";
      const accepts = Array.isArray(opt.accept) ? opt.accept.map(x => String(x).toLowerCase()) : [];
      const hasVideo = accepts.some(x => VIDEO_EXT_SET.has(x));
      const images = !accepts.length || accepts.some(x => ["jpg", "png", "gif", "webp"].includes(x));
      pick.onclick = async () => {
        let p = null;
        if (editor && opt.key === "src") p = await pickEditorSource(editor);
        else if (hasVideo && window.neos.pickMedia) p = await window.neos.pickMedia();
        else if (images) p = await window.neos.pickImage();
        else p = await window.neos.pickFile(accepts);
        if (p) {
          input.value = p;
          input.title = p;
          input.scrollLeft = input.scrollWidth;
          emit(p, { immediate: true });
        }
      };
      r.append(input, pick);
      row.append(r);
      controls.set(opt.key, { opt, sync });
    } else {
      const isNum = opt.type === "number";
      if (isPairedNumber) row.classList.add("opt-num-pair");
      else if (inline && isNum) row.classList.add("opt-num-single");
      else if (inline && shortLabel) row.classList.add("opt-inline");
      const input = /** @type {HTMLInputElement} */ (el("input", isNum && inline ? "field opt-num-input" : "field"));
      input.type = isNum ? "number" : "text";
      if (isNum) input.inputMode = "decimal";
      else input.spellcheck = false;
      input.name = opt.key;
      input.id = idPrefix + opt.key;
      input.placeholder = opt.default != null ? String(opt.default) : "";
      lbl.htmlFor = input.id;
      const sync = (val, cfg) => {
        if (cfg?.skipFocused && document.activeElement === input) return;
        input.value = val || "";
      };
      sync(value);
      if (inline) {
        input.oninput = () => emit(input.value.trim(), { immediate: false });
        input.onkeydown = e => {
          if (e.key === "Enter" && !e.isComposing) {
            e.preventDefault();
            emit(input.value.trim(), { immediate: true });
          }
        };
      }
      input.onchange = () => emit(input.value.trim(), { immediate: true });
      row.append(input);
      controls.set(opt.key, { opt, sync });
    }
    return row;
  });
  return { rows, controls };
}

function syncScreenOptionControls(draft, options, cfg) {
  if (!draft || !draft.controls) return;
  for (const [key, ctl] of draft.controls.entries()) {
    ctl.sync(options ? options[key] : undefined, cfg);
  }
}

async function commitScreenOptions(draft) {
  if (!draft) return;
  if (draft.timer) { clearTimeout(draft.timer); draft.timer = null; }
  draft.dirty = false;
  if (draft.sending) { draft.queued = true; return; }
  const target = S.pages[draft.index];
  if (!target || target.name !== draft.name) return;
  const nextEntry = joinEntry(draft.name, draft.options);
  if (nextEntry === target.entry) return;
  draft.sending = true;
  let ok = false;
  try {
    ok = !!(await setPagesFrom(api("POST", "/api/pages/replace", { index: draft.index, entry: nextEntry })));
    if (ok && S.drawer && S.drawer.mode === "edit" && S.drawer.index === draft.index) {
      S.drawer.options = { ...(S.pages[draft.index]?.options || draft.options) };
      renderOptions();
      updateDrawerPreview(true);
    }
  } finally {
    draft.sending = false;
  }
  if (draft.queued) {
    draft.queued = false;
    void commitScreenOptions(draft);
    return;
  }
  if (S.screenOpt === draft && !draft.dirty) {
    const fresh = S.pages[draft.index];
    if (fresh && fresh.name === draft.name) {
      draft.options = { ...(fresh.options || {}) };
      syncScreenOptionControls(draft, draft.options, { skipFocused: ok });
    }
  }
}

function renderScreenOptions() {
  const host = $("#screen-options");
  if (!host) return;
  const r = S.status && S.status.runner;
  const shown = !!(r && r.state === "running" && r.visible !== false && Number.isInteger(r.page_index));
  const idx = shown ? r.page_index : -1;
  const page = idx >= 0 ? S.pages[idx] : null;
  const w = page ? widget(page.name) : null;
  const options = w && Array.isArray(w.options) ? w.options : [];
  if (!page || !options.length) {
    if (S.screenOpt && (S.screenOpt.timer || S.screenOpt.dirty)) void commitScreenOptions(S.screenOpt);
    host.classList.add("hidden");
    if (S.screenOpt) {
      host.replaceChildren();
      S.screenOpt = null;
    }
    return;
  }
  const editor = mediaEditor(w);
  const key = JSON.stringify([idx, page.name, options, editor]);
  host.classList.remove("hidden");
  if (S.screenOpt && S.screenOpt.key === key) {
    if (!S.screenOpt.sending && !S.screenOpt.dirty && !S.screenOpt.timer) {
      S.screenOpt.options = { ...(page.options || {}) };
      syncScreenOptionControls(S.screenOpt, S.screenOpt.options, { skipFocused: true });
    }
    return;
  }
  if (S.screenOpt && (S.screenOpt.timer || S.screenOpt.dirty)) void commitScreenOptions(S.screenOpt);
  const draft = {
    key,
    index: idx,
    name: page.name,
    options: { ...(page.options || {}) },
    controls: null,
    timer: null,
    sending: false,
    queued: false,
    dirty: false,
  };
  const { rows, controls } = buildOptionRows({
    options,
    editor,
    values: draft.options,
    idPrefix: "screen-opt-",
    inline: true,
    onChange: (opt, val, meta) => {
      setOptionValue(draft.options, opt, val);
      if (meta && meta.immediate === false) {
        draft.dirty = true;
        if (draft.timer) clearTimeout(draft.timer);
        draft.timer = setTimeout(() => { void commitScreenOptions(draft); }, 450);
      } else {
        void commitScreenOptions(draft);
      }
    },
  });
  draft.controls = controls;
  S.screenOpt = draft;
  host.replaceChildren(...rows);
}

function hasNativeInterestFor() {
  return typeof HTMLButtonElement !== "undefined" && "interestForElement" in HTMLButtonElement.prototype;
}

function ensureScreenBindingData() {
  if (!S.base || typeof KB === "undefined") return;
  if (!KB.knobs && typeof loadKnobs === "function") void loadKnobs();
  if (!KB.state && !KB.loading && !S.screenKbProbed && typeof loadKeyboard === "function") {
    S.screenKbProbed = true;
    void loadKeyboard();
  }
}

function resolveScreenActionTooltip(action) {
  const triggers = Array.isArray(action?.triggers) ? action.triggers : [];
  if (typeof screenActionBindings === "function") {
    return screenActionBindings(
      triggers,
      typeof KB !== "undefined" ? KB.state : null,
      typeof KB !== "undefined" ? KB.knobs : null,
      { kbLoading: typeof KB !== "undefined" && !!KB.loading },
    );
  }
  return {
    slots: [],
    bindings: [],
    state: triggers.length ? "unavailable" : "click_only",
    hint: triggers.length ? "未读到键盘键位" : "仅点击触发",
    summary: triggers.length ? "未读到键盘键位" : "仅点击触发",
  };
}

function applyScreenActionTooltip(tip, btn, info) {
  if (hasNativeInterestFor()) {
    if (btn.title) btn.title = "";
  } else {
    btn.title = info.summary;
  }
  if (info.state === "bound") {
    const wrap = el("span", "tip-bindings");
    info.bindings.forEach((b, idx) => {
      if (idx > 0) wrap.append(el("span", "tip-sep", "或"));
      const chord = el("span", "tip-chord");
      b.parts.forEach((part, pIdx) => {
        if (pIdx > 0) chord.append(el("span", "tip-plus", "+"));
        chord.append(el("kbd", null, part));
      });
      wrap.append(chord);
    });
    tip.replaceChildren(el("span", "visually-hidden", "当前绑定键位："), wrap);
  } else {
    tip.replaceChildren(el("span", "tip-empty", info.hint));
  }
}

function renderScreenActions() {
  const host = $("#screen-actions");
  if (!host) return;
  const r = S.status && S.status.runner;
  const shown = !!(r && r.state === "running" && r.visible !== false && Number.isInteger(r.page_index));
  const idx = shown ? r.page_index : -1;
  const page = idx >= 0 ? S.pages[idx] : null;
  const w = page ? widget(page.name) : null;
  if (typeof pageServices !== "undefined") pageServices.mount("screen-service", w);
  const actions = w && Array.isArray(w.actions)
    ? w.actions.filter(a => a && typeof a.id === "string" && a.id &&
      !(w.native_control === "pip" && a.id === "stop"))
    : [];
  if (!page || !actions.length) {
    host.classList.add("hidden");
    if (S.screenActKey || S.screenActTipKey || host.children.length) {
      host.replaceChildren();
      S.screenActKey = "";
      S.screenActTipKey = "";
      S.screenActItems = [];
    }
    return;
  }
  const key = JSON.stringify([idx, page.name, actions.map(a => [a.id, a.label || a.id, a.triggers || []])]);
  const infos = actions.map(a => resolveScreenActionTooltip(a));
  const tipKey = JSON.stringify([key, hasNativeInterestFor(), infos.map(i => [i.state, i.summary])]);
  host.classList.remove("hidden");
  if (S.screenActKey === key) {
    if (S.screenActTipKey === tipKey) return;
    S.screenActTipKey = tipKey;
    S.screenActItems.forEach((item, i) => {
      if (infos[i]) applyScreenActionTooltip(item.tip, item.btn, infos[i]);
    });
    return;
  }
  S.screenActKey = key;
  S.screenActTipKey = tipKey;
  const items = [];
  const nodes = [];
  actions.forEach((a, i) => {
    const label = a.label || a.id;
    const tipId = `screen-act-tip-${i}`;
    const btn = /** @type {HTMLButtonElement} */ (el("button", i === 0 ? "pill screen-action-main" : "pill", label));
    btn.type = "button";
    btn.dataset.action = a.id;
    btn.setAttribute("interestfor", tipId);
    btn.setAttribute("aria-describedby", tipId);
    btn.onclick = () => { void act(() => api("POST", "/api/screen/action", { action: a.id })); };
    const tip = el("div", "screen-action-tip");
    tip.id = tipId;
    tip.setAttribute("popover", "hint");
    tip.setAttribute("role", "tooltip");
    applyScreenActionTooltip(tip, btn, infos[i]);
    items.push({ btn, tip, action: a });
    nodes.push(btn, tip);
  });
  S.screenActItems = items;
  host.replaceChildren(...nodes);
}

function highlightCurrent() {
  const r = S.status && S.status.runner;
  const current = r && r.state === "running" && r.visible !== false ? r.page_index : null;
  for (const slot of $$(".slot.user")) slot.classList.toggle("current", Number(slot.dataset.index) === current);
}

// drag and drop: cycle slots move, library cards add, OS media / HTML files drop straight in
let drag = null;
function dragSource(node, kind, value) {
  node.addEventListener("dragstart", e => {
    drag = { kind, value };
    e.dataTransfer.effectAllowed = kind === "index" ? "move" : "copy";
    e.dataTransfer.setData("text/plain", String(value));
    node.classList.add("dragging");
  });
  node.addEventListener("dragend", () => { drag = null; node.classList.remove("dragging"); clearDrop(); });
}
function clearDrop() {
  $$(".drop-before, .drop-after, .file-drop-active").forEach(n => n.classList.remove("drop-before", "drop-after", "file-drop-active"));
}

async function handleDroppedFilesOnCycle(paths, position) {
  if (!paths.length) return;
  const mediaFiles = paths.filter(p => MEDIA_PATH_RE.test(p));
  const htmlFiles = paths.filter(p => HTML_PATH_RE.test(p));
  if (!mediaFiles.length && !htmlFiles.length) {
    toast("仅支持拖入图片、动图、视频或 .html 屏幕页面", true);
    return;
  }
  let pos = Math.min(position, S.pages.length);
  if (mediaFiles.length) {
    const room = MAX_PAGES - S.pages.length;
    if (room <= 0) {
      openDrawer({ mode: "add", name: "neos_media", initialOptions: { src: mediaFiles[0] } });
      toast("旋钮循环已满（8 个），可直接存入离线 Page 5", true);
      return;
    }
    const batch = mediaFiles.slice(0, room);
    let added = 0;
    for (const file of batch) {
      const entry = joinEntry("neos_media", { src: file });
      const ok = await setPagesFrom(api("POST", "/api/pages/add", { entry, position: pos }));
      if (ok) { added++; pos++; }
    }
    if (added === 1) {
      toast(`已添加 ${fileBasename(batch[0])} 到 ${labelOf(pos - 1)}（点卡片可设全屏/倍速或存入 Page 5）`);
    } else if (added > 1) {
      const extra = mediaFiles.length > batch.length ? `（已达 8 页上限，其余 ${mediaFiles.length - batch.length} 个未添加）` : "";
      toast(`已批量添加 ${added} 个媒体页面${extra}`);
    }
  }
  for (const htmlFile of htmlFiles) {
    await importHtmlInteractive(htmlFile, { addAt: Math.min(pos, S.pages.length) });
    pos++;
  }
}

function dropTarget(node, index) {
  // Both halves are targets, so even a full cycle allows moving a page to the end.
  const after = e => e.clientY >= node.getBoundingClientRect().top + node.offsetHeight / 2;
  node.addEventListener("dragover", e => {
    if (!hasExternalFiles(e) && (!drag || (drag.kind === "entry" && S.pages.length >= MAX_PAGES))) return;
    e.preventDefault();
    e.stopPropagation();
    clearDrop();
    node.classList.add(after(e) ? "drop-after" : "drop-before");
  });
  node.addEventListener("dragleave", e => {
    if (!node.contains(e.relatedTarget)) node.classList.remove("drop-before", "drop-after");
  });
  node.addEventListener("drop", e => {
    e.preventDefault();
    e.stopPropagation();
    const position = index + Number(after(e));
    clearDrop();
    if (hasExternalFiles(e)) {
      handleDroppedFilesOnCycle(extractDroppedPaths(e), position);
      return;
    }
    if (!drag) return;
    const d = drag; drag = null;
    if (d.kind === "index") {
      const from = d.value;
      movePage(from, position > from ? position - 1 : position);
    } else {
      const w = widget(d.value);
      if (isMediaWidget(w)) {
        pickFileAndOpenDrawer(w, Math.min(position, S.pages.length));
        return;
      }
      setPagesFrom(api("POST", "/api/pages/add", { entry: d.value, position: Math.min(position, S.pages.length) }), `已添加到 ${labelOf(Math.min(position, S.pages.length))}`);
    }
  });
}

async function pickFileAndOpenDrawer(w, insertPosition = null) {
  const name = w.name;
  const editor = mediaEditor(w);
  if (!editor) return openDrawer({ mode: "add", name, insertPosition });
  const picked = await pickEditorSource(editor);
  if (!picked) return;
  openDrawer({ mode: "add", name, initialOptions: { src: picked }, insertPosition });
}

function addMediaQuick() {
  const w = widget("neos_media") || { name: "neos_media", title: "图片 / 动图 / 视频", options: [] };
  return pickFileAndOpenDrawer(w);
}

async function importHtmlInteractive(filePath, { addAt = null } = {}) {
  if (!window.neos || !window.neos.importHtml) return;
  const res = await window.neos.importHtml(filePath);
  if (!res || res.canceled) return;
  if (!res.ok || !res.name) {
    toast(`导入 HTML 失败：${(res && res.error) || "未知错误"}`, true);
    return;
  }
  await loadWidgets().catch(() => {});
  if (addAt != null && S.pages.length < MAX_PAGES) {
    await setPagesFrom(api("POST", "/api/pages/add", { entry: res.name, position: addAt }), `已导入并添加 ${res.name} 到 ${labelOf(addAt)}`);
    return;
  }
  toast(res.alreadyPresent ? `${res.name}.html 已在自定义页面目录中` : `已导入自定义页面 ${res.name}.html`);
  openDrawer({ mode: "add", name: res.name });
}

async function setPagesFrom(promise, done) {
  const pages = await act(() => promise, done);
  if (pages) { S.pages = pages; renderCycle(); renderLibrary(); }
  return pages;
}
function removePage(i) {
  if (S.pages.length <= 1) { toast("至少保留一个页面", true); return; }
  return setPagesFrom(api("POST", "/api/pages/remove", { index: i }), `已移除 ${S.pages[i].title}`);
}

// --- library ---------------------------------------------------------------------------------------------
// Keep thumbnails through filtering and reordering. Reloading the catalog gives us fresh widget objects.
const libraryThumbs = new WeakMap();
function setLibraryFilter(filter) {
  const valid = filter === "all" || Boolean(CATEGORY[filter]);
  S.filter = valid ? filter : "all";
  $$("#filters .pill").forEach(x => {
    const active = x.dataset.filter === S.filter;
    x.classList.toggle("active", active);
    x.setAttribute("aria-pressed", String(active));
  });
  renderLibrary();
}
function buildLibraryCard(w, used, full) {
  const card = el("div", "card");
  card.dataset.name = w.name;
  const editor = mediaEditor(w);
  const mediaCard = !!editor;
  card.draggable = true;
  const preview = el("button", "card-preview");
  preview.type = "button";
  preview.setAttribute("aria-label", `预览 ${w.title}`);
  const src = previewUrl(w.name, labelOf(0), 240);
  let image = libraryThumbs.get(w);
  if (image?.querySelector("img:not(.failed)")?.src !== src) {
    image = thumb(src);
    libraryThumbs.set(w, image);
  }
  preview.append(image);
  card.append(preview);
  const title = el("div", "title");
  title.append(el("span", null, w.title));
  const add = el("button", "pill add", mediaCard ? "选择文件" : used.has(w.name) ? "再添加" : "添加");
  add.type = "button";
  add.setAttribute("aria-label", mediaCard ? "选择媒体文件" : `添加 ${w.title}`);
  add.disabled = !mediaCard && full;
  add.title = mediaCard
    ? `选择本地${editor === "image" ? "图片" : "图片、动图或视频"}，添加到旋钮或存入离线 Page 5`
    : (full ? "旋钮循环已满（8 个）" : "添加到旋钮循环末尾");
  add.onclick = e => {
    e.stopPropagation();
    if (mediaCard) { pickFileAndOpenDrawer(w); return; }
    setPagesFrom(api("POST", "/api/pages/add", { entry: w.name }), `已添加到 ${labelOf(S.pages.length)}`);
  };
  title.append(add);
  const chips = el("div", "chips");
  for (const label of used.get(w.name) || []) chips.append(el("span", "chip on", `在 ${label}`));
  card.append(title, chips);
  card.title = w.description || w.title;
  card.onclick = () => openDrawer({ mode: "add", name: w.name });
  dragSource(card, "entry", w.name);
  return card;
}
function renderLibrary() {
  const query = $("#library-search").value.trim().toLowerCase();
  const used = new Map();
  S.pages.forEach(p => { if (!used.has(p.name)) used.set(p.name, []); used.get(p.name).push(p.label); });
  const hasUnifiedMedia = S.widgets.some(w => w.name === "neos_media");
  const items = S.widgets.filter(w => {
    const cat = widgetCategory(w);
    if (S.filter === "custom") {
      if (w.group !== "custom" && w.group !== "extra" && cat !== "custom") return false;
    } else if (S.filter !== "all" && cat !== S.filter) {
      return false;
    }
    if (query) {
      const catLabel = w.category_label || CATEGORY[cat] || "";
      const grpLabel = GROUP[w.group] || "";
      if (![w.title, w.name, w.description, catLabel, grpLabel].some(s => s?.toLowerCase().includes(query))) return false;
    }
    // Hide legacy duplicate neos_photo card when unified neos_media exists (unless already in cycle).
    if (hasUnifiedMedia && w.name === "neos_photo" && !used.has("neos_photo")) return false;
    return true;
  });
  const full = S.pages.length >= MAX_PAGES;
  const host = $("#library");
  if (!items.length) {
    host.classList.remove("grouped");
    if (query) {
      const box = el("div", "empty-library-box");
      const acts = el("div", "empty-library-actions");
      if (S.filter !== "all") {
        const allBtn = el("button", "pill", "查看全部分类");
        allBtn.type = "button";
        allBtn.onclick = () => setLibraryFilter("all");
        acts.append(allBtn);
      }
      const reset = el("button", "pill", "清空搜索");
      reset.type = "button";
      reset.onclick = () => { $("#library-search").value = ""; renderLibrary(); $("#library-search").focus(); };
      acts.append(reset);
      box.append(el("span", "dim", "当前分类没有匹配的页面"), acts);
      host.replaceChildren(box);
    } else if (S.filter === "custom") {
      const box = el("div", "empty-library-box");
      box.append(el("div", "dim", "导入 HTML 文件，或将它拖到这里。"));
      const acts = el("div", "empty-library-actions");
      const imp = el("button", "pill primary", "导入 HTML…");
      imp.type = "button";
      imp.onclick = () => importHtmlInteractive();
      acts.append(imp);
      if (S.info?.customDir) {
        const dirBtn = el("button", "pill", "打开文件夹");
        dirBtn.type = "button";
        dirBtn.onclick = () => window.neos.openPath(S.info.customDir);
        acts.append(dirBtn);
      }
      box.append(acts);
      host.replaceChildren(box);
    } else {
      host.replaceChildren(el("div", "dim", "没有页面"));
    }
    return;
  }
  if (S.filter === "all") {
    host.classList.add("grouped");
    const buckets = new Map(CATEGORIES.map(c => [c.id, []]));
    for (const w of items) {
      const cat = widgetCategory(w);
      if (!buckets.has(cat)) buckets.set(cat, []);
      buckets.get(cat).push(w);
    }
    const sections = [];
    for (const c of CATEGORIES) {
      const list = buckets.get(c.id);
      if (!list || !list.length) continue;
      const groupEl = el("div", "library-group");
      groupEl.dataset.category = c.id;
      const head = el("div", "library-group-head");
      head.append(el("h4", null, c.label), el("span", "library-group-count", String(list.length)));
      const grid = el("div", "library-grid");
      grid.append(...list.map(w => buildLibraryCard(w, used, full)));
      groupEl.append(head, grid);
      sections.push(groupEl);
    }
    host.replaceChildren(...sections);
    return;
  }
  host.classList.remove("grouped");
  const grid = el("div", "library-grid");
  grid.append(...items.map(w => buildLibraryCard(w, used, full)));
  host.replaceChildren(grid);
}

// --- drawer: one page, its options and preview ------------------------------------------------------------
/** @param {unknown} rawUrl */
function sanitizeCreditUrl(rawUrl) {
  if (typeof rawUrl !== "string") return "";
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 512 || /[\s\u0000-\u001f]/.test(trimmed)) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password) return "";
    return parsed.toString();
  } catch {
    return "";
  }
}

/** @param {unknown} rawUrl */
function openSafeExternalUrl(rawUrl) {
  const safe = sanitizeCreditUrl(rawUrl);
  if (safe) window.neos?.openExternalUrl?.(safe);
}

/** @param {Array<{ label?: string, text?: string, url?: string }> | undefined} credits */
function renderDrawerCredits(credits) {
  const box = $("#d-credits");
  if (!box) return;
  const list = Array.isArray(credits) ? credits.filter(c => c && typeof c.text === "string" && c.text.trim()) : [];
  if (!list.length) {
    box.replaceChildren();
    box.classList.add("hidden");
    return;
  }
  const nodes = list.map(item => {
    const li = el("li", "d-credit-item");
    if (typeof item.label === "string" && item.label.trim()) {
      li.append(el("span", "d-credit-label", item.label.trim()));
    }
    const text = String(item.text).trim();
    const safeUrl = sanitizeCreditUrl(item.url);
    if (safeUrl) {
      const btn = /** @type {HTMLButtonElement} */ (el("button", "d-credit-link"));
      btn.type = "button";
      btn.append(document.createTextNode(text), el("span", "d-credit-ext", "↗"));
      btn.lastElementChild?.setAttribute("aria-hidden", "true");
      btn.onclick = () => openSafeExternalUrl(safeUrl);
      li.append(btn);
    } else {
      li.append(el("span", "d-credit-text", text));
    }
    return li;
  });
  box.replaceChildren(...nodes);
  box.classList.remove("hidden");
}

let drawerOrigin = null;
function openDrawer(spec) {
  let name, options, label;
  if (spec.mode === "edit") {
    const p = S.pages[spec.index];
    if (!p) return;
    // The service may already have migrated options from an older entry format.
    name = p.name ?? splitEntry(p.entry).name;
    options = p.options ?? splitEntry(p.entry).options;
    label = p.label;
  } else {
    name = spec.name;
    options = { ...(spec.initialOptions || {}) };
    const pos = spec.insertPosition != null ? Math.min(spec.insertPosition, S.pages.length) : S.pages.length;
    label = labelOf(pos);
  }
  const w = widget(name) || { name, title: name, description: "", options: [], path: "", fps: 1, group: "extra" };
  const isMedia = isMediaWidget(w);
  S.drawer = { ...spec, name, options: { ...options }, label, widget: w };
  $("#d-label").textContent = spec.mode === "edit" ? label : `将成为 ${label}`;
  $("#d-title").textContent = w.title;
  $("#d-desc").textContent = w.description;
  renderDrawerCredits(w.credits);
  const meta = $("#d-meta");
  let fps = `${w.fps} fps`;
  if (w.adaptive) {
    fps = w.max_fps ? `自适应 · 最高 ${w.max_fps} fps` : "自适应帧率";
  }
  const catId = widgetCategory(w);
  const metaChips = [el("span", "chip", w.category_label || CATEGORY[catId] || GROUP[w.group] || w.group)];
  if (w.group === "classic") metaChips.push(el("span", "chip", "经典"));
  else if ((w.group === "custom" || w.group === "extra") && catId !== "custom") metaChips.push(el("span", "chip", GROUP[w.group] || w.group));
  metaChips.push(el("span", "chip", fps), el("span", "chip", w.status_bar ? "原厂状态栏" : "无状态栏"), el("span", "chip", `${name}.html`));
  meta.replaceChildren(...metaChips);
  renderDrawerVariants();
  renderOptions();
  const primary = $("#d-primary");
  primary.textContent = spec.mode === "edit" ? "保存" : (isMedia ? `添加到旋钮（${label}）` : "添加到旋钮");
  primary.disabled = spec.mode === "add" && S.pages.length >= MAX_PAGES;
  $("#d-remove").classList.toggle("hidden", spec.mode !== "edit");
  $("#d-remove").disabled = S.pages.length <= 1;
  if (primary.disabled) $("#d-label").textContent = "旋钮循环已满";
  $("#d-save-page5").classList.toggle("hidden", !isMedia);
  $("#d-dest-hint").classList.toggle("hidden", !(isMedia && spec.mode === "add"));
  $("#d-file").classList.toggle("hidden", !w.path);
  updateDrawerPreview(true);
  if ($("#drawer").classList.contains("hidden")) drawerOrigin = document.activeElement;
  $(".shell").inert = $(".titlebar").inert = true;
  $("#d-details").open = false;
  $("#scrim").classList.remove("hidden");
  $("#drawer").classList.remove("hidden");
  $("#drawer").scrollTop = 0;
  $("#d-close").focus({ preventScroll: true });
}
function closeDrawer() {
  if (!S.drawer) return;
  const { index, name } = S.drawer;
  S.drawer = null;
  if (typeof pageServices !== "undefined") pageServices.mount("drawer-service", null);
  clearTimeout(drawerPreviewTimer);
  if (drawerCrop) drawerCrop.clear();
  $("#d-crop-stage")?.classList.add("hidden");
  $("#d-crop-bar")?.classList.add("hidden");
  $("#drawer").classList.add("hidden");
  $("#scrim").classList.add("hidden");
  $(".shell").inert = $(".titlebar").inert = false;
  const fallback = index != null ? $$(".slot-edit")[index] : $$(".card").find(c => c.dataset.name === name)?.querySelector(".card-preview");
  const target = drawerOrigin?.isConnected ? drawerOrigin : fallback;
  (target || $("#screen-add")).focus({ preventScroll: true });
  drawerOrigin = null;
}

function clampNum(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function parseCropFloat(raw, fallback, lo, hi) {
  if (raw == null || raw === "") return fallback;
  const n = Number(raw);
  return Number.isFinite(n) ? clampNum(n, lo, hi) : fallback;
}
function fmtCrop(v, digits) { return v.toFixed(digits).replace(/\.?0+$/, ""); }
function localMediaUrl(src) {
  const s = String(src || "").trim();
  if (!s || /^[a-z]+:\/\//i.test(s)) return "";
  const norm = s.replace(/\\/g, "/");
  const encoded = encodeURI(norm).replace(/[#?]/g, encodeURIComponent);
  return (norm.startsWith("/") ? "file://" : "file:///") + encoded;
}
function isDefaultCrop(z, cx, cy) {
  return Math.abs(z - 1) < 0.005 && Math.abs(cx - 0.5) < 0.002 && Math.abs(cy - 0.5) < 0.002;
}

/**
 * Interactive drag-to-pan and wheel/slider zoom crop stage (shared by drawer and Page 5 modal).
 * @param {{
 *   stageEl: HTMLElement,
 *   barEl: HTMLElement,
 *   sliderEl: HTMLInputElement,
 *   valEl: HTMLElement,
 *   resetEl: HTMLButtonElement,
 *   hintEl: HTMLElement,
 *   mode: "drawer" | "page5",
 *   onChange: (crop: { zoom: number, cx: number, cy: number, switchToCover?: boolean }) => void,
 *   onError?: () => void,
 * }} cfg
 */
function createCropController(cfg) {
  let state = { src: "", url: "", isVideo: false, full: true, fit: "cover", pill: false, label: "", speed: 1,
                zoom: 1, cx: 0.5, cy: 0.5, natW: 0, natH: 0 };
  /** @type {HTMLDivElement | null} */
  let viewport = null;
  /** @type {HTMLImageElement | HTMLVideoElement | null} */
  let mediaEl = null;
  /** @type {HTMLImageElement | null} */
  let stripEl = null;
  /** @type {HTMLDivElement | null} */
  let pillEl = null;

  function clear() {
    if (mediaEl instanceof HTMLVideoElement) {
      mediaEl.pause();
      mediaEl.removeAttribute("src");
      mediaEl.load();
    }
    cfg.stageEl.replaceChildren();
    viewport = null;
    mediaEl = null;
    stripEl = null;
    pillEl = null;
    state.src = "";
    state.url = "";
    state.natW = 0;
    state.natH = 0;
  }

  function applyTransform() {
    if (!mediaEl || !viewport) return;
    const cover = state.fit !== "contain";
    viewport.classList.toggle("interactive", cover);
    mediaEl.style.objectFit = cover ? "cover" : "contain";
    if (cover) {
      const pos = `${state.cx * 100}% ${state.cy * 100}%`;
      mediaEl.style.objectPosition = pos;
      mediaEl.style.transform = state.zoom > 1 ? `scale(${state.zoom})` : "";
      mediaEl.style.transformOrigin = pos;
    } else {
      mediaEl.style.objectPosition = "50% 50%";
      mediaEl.style.transform = "";
      mediaEl.style.transformOrigin = "";
    }
    const zDisplay = cover ? state.zoom : 1;
    cfg.sliderEl.value = String(zDisplay);
    cfg.valEl.textContent = `${zDisplay.toFixed(2)}×`;
    cfg.resetEl.disabled = !cover || isDefaultCrop(state.zoom, state.cx, state.cy);
    if (!cover) {
      cfg.hintEl.textContent = "完整显示不裁切，拖动缩放滑块可切换裁切";
    } else if (cfg.mode === "page5") {
      const sz = page5Size();
      cfg.hintEl.textContent = `${sz.width}×${sz.height}：拖动调整位置，滚轮缩放，双击重置`;
    } else {
      cfg.hintEl.textContent = "拖动画面调整位置，滚轮缩放，双击重置";
    }
  }

  function layoutBox() {
    if (!viewport) return;
    const isFull = cfg.mode === "page5" || state.full;
    if (isFull) {
      Object.assign(viewport.style, { left: "0%", top: "0%", width: "100%", height: "100%" });
    } else {
      Object.assign(viewport.style, { left: "29.1667%", top: "5.5556%", width: "66.6667%", height: "88.8889%" });
    }
    if (stripEl) stripEl.classList.toggle("hidden", isFull);
    if (pillEl) {
      pillEl.textContent = state.label || labelOf(0);
      pillEl.classList.toggle("hidden", cfg.mode === "page5" || !state.pill);
    }
  }

  function zoomAround(nextZoom, anchorU, anchorV, switchToCover = false) {
    const z1 = state.fit === "contain" ? 1 : state.zoom;
    const z2 = clampNum(nextZoom, 1, 4);
    const rect = viewport ? viewport.getBoundingClientRect() : null;
    if (rect && rect.width > 0 && rect.height > 0 && state.natW > 0 && state.natH > 0) {
      const s0 = Math.max(rect.width / state.natW, rect.height / state.natH);
      const dw1 = state.natW * s0 * z1, dh1 = state.natH * s0 * z1;
      const dw2 = state.natW * s0 * z2, dh2 = state.natH * s0 * z2;
      const overX2 = dw2 - rect.width, overY2 = dh2 - rect.height;
      if (overX2 > 0.5) {
        const srcX = (anchorU * rect.width + (dw1 - rect.width) * state.cx) / dw1;
        state.cx = clampNum((srcX * dw2 - anchorU * rect.width) / overX2, 0, 1);
      } else {
        state.cx = 0.5;
      }
      if (overY2 > 0.5) {
        const srcY = (anchorV * rect.height + (dh1 - rect.height) * state.cy) / dh1;
        state.cy = clampNum((srcY * dh2 - anchorV * rect.height) / overY2, 0, 1);
      } else {
        state.cy = 0.5;
      }
    }
    state.zoom = z2;
    if (switchToCover) state.fit = "cover";
    applyTransform();
    cfg.onChange({ zoom: state.zoom, cx: state.cx, cy: state.cy, switchToCover });
  }

  function resetCrop() {
    state.zoom = 1;
    state.cx = 0.5;
    state.cy = 0.5;
    applyTransform();
    cfg.onChange({ zoom: 1, cx: 0.5, cy: 0.5 });
  }

  function bindViewport(vp) {
    let dragging = false, startX = 0, startY = 0, startCx = 0.5, startCy = 0.5, overX = 0, overY = 0;
    vp.addEventListener("pointerdown", e => {
      if (e.button !== 0 || state.fit === "contain") return;
      const rect = vp.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      if (state.natW > 0 && state.natH > 0) {
        const s0 = Math.max(rect.width / state.natW, rect.height / state.natH);
        overX = state.natW * s0 * state.zoom - rect.width;
        overY = state.natH * s0 * state.zoom - rect.height;
      } else {
        overX = rect.width * Math.max(0.5, state.zoom - 1);
        overY = rect.height * Math.max(0.5, state.zoom - 1);
      }
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      startCx = state.cx;
      startCy = state.cy;
      vp.classList.add("dragging");
      try { vp.setPointerCapture(e.pointerId); } catch (_) { /* ignore */ }
      e.preventDefault();
    });
    vp.addEventListener("pointermove", e => {
      if (!dragging) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;
      if (overX > 0.5) state.cx = clampNum(startCx - dx / overX, 0, 1);
      if (overY > 0.5) state.cy = clampNum(startCy - dy / overY, 0, 1);
      applyTransform();
      cfg.onChange({ zoom: state.zoom, cx: state.cx, cy: state.cy });
    });
    const endDrag = e => {
      if (!dragging) return;
      dragging = false;
      vp.classList.remove("dragging");
      try { vp.releasePointerCapture(e.pointerId); } catch (_) { /* ignore */ }
    };
    vp.addEventListener("pointerup", endDrag);
    vp.addEventListener("pointercancel", endDrag);
    vp.addEventListener("dblclick", e => {
      if (state.fit === "contain") return;
      e.preventDefault();
      resetCrop();
    });
    vp.addEventListener("wheel", e => {
      e.preventDefault();
      const rect = vp.getBoundingClientRect();
      const u = rect.width > 0 ? clampNum((e.clientX - rect.left) / rect.width, 0, 1) : 0.5;
      const v = rect.height > 0 ? clampNum((e.clientY - rect.top) / rect.height, 0, 1) : 0.5;
      const factor = Math.exp(-e.deltaY * 0.002);
      const cur = state.fit === "contain" ? 1 : state.zoom;
      const next = clampNum(cur * factor, 1, 4);
      const switchToCover = state.fit === "contain" && next > 1.005;
      if (state.fit === "contain" && !switchToCover) return;
      zoomAround(next, u, v, switchToCover);
    }, { passive: false });
  }

  cfg.sliderEl.addEventListener("input", () => {
    const next = clampNum(Number(cfg.sliderEl.value) || 1, 1, 4);
    const switchToCover = state.fit === "contain" && next > 1.005;
    if (state.fit === "contain" && !switchToCover) return;
    zoomAround(next, 0.5, 0.5, switchToCover);
  });
  cfg.resetEl.addEventListener("click", () => resetCrop());

  function sync(next) {
    const url = localMediaUrl(next.src);
    if (!url) { clear(); return false; }
    const isVideo = VIDEO_PATH_RE.test(next.src);
    const reload = url !== state.url || isVideo !== state.isVideo || !viewport || !mediaEl;
    state.src = next.src;
    state.full = !!next.full;
    state.fit = next.fit === "contain" ? "contain" : "cover";
    state.pill = next.pill !== false;
    state.label = next.label || labelOf(0);
    state.speed = clampNum(Number(next.speed) || 1, 0.25, 4);
    state.zoom = parseCropFloat(next.zoom, 1, 1, 4);
    state.cx = parseCropFloat(next.cx, 0.5, 0, 1);
    state.cy = parseCropFloat(next.cy, 0.5, 0, 1);

    if (reload) {
      clear();
      state.src = next.src;
      state.url = url;
      state.isVideo = isVideo;
      if (cfg.mode === "drawer") {
        const stripSrc = artUrl("page5_bg.jpg");
        if (stripSrc) {
          stripEl = /** @type {HTMLImageElement} */ (el("img", "crop-strip"));
          stripEl.src = stripSrc;
          stripEl.alt = "";
          stripEl.draggable = false;
          cfg.stageEl.append(stripEl);
        }
      }
      viewport = /** @type {HTMLDivElement} */ (el("div", "crop-viewport"));
      if (isVideo) {
        const video = /** @type {HTMLVideoElement} */ (el("video", "crop-media"));
        video.autoplay = true;
        video.loop = true;
        video.muted = true;
        video.playsInline = true;
        video.preload = "auto";
        video.playbackRate = state.speed;
        video.onloadedmetadata = () => {
          state.natW = video.videoWidth || 0;
          state.natH = video.videoHeight || 0;
          video.playbackRate = state.speed;
          video.play().catch(() => {});
          applyTransform();
        };
        video.onerror = () => { clear(); if (cfg.onError) cfg.onError(); };
        video.src = url;
        mediaEl = video;
      } else {
        const img = /** @type {HTMLImageElement} */ (el("img", "crop-media"));
        img.alt = "";
        img.draggable = false;
        img.onload = () => {
          state.natW = img.naturalWidth || 0;
          state.natH = img.naturalHeight || 0;
          applyTransform();
        };
        img.onerror = () => { clear(); if (cfg.onError) cfg.onError(); };
        img.src = url;
        mediaEl = img;
      }
      const grid = el("div", "crop-grid");
      viewport.append(mediaEl, grid);
      bindViewport(viewport);
      cfg.stageEl.append(viewport);
      if (cfg.mode === "drawer") {
        pillEl = /** @type {HTMLDivElement} */ (el("div", "crop-pill", state.label));
        cfg.stageEl.append(pillEl);
      }
    } else if (mediaEl instanceof HTMLVideoElement) {
      mediaEl.playbackRate = state.speed;
    }
    layoutBox();
    applyTransform();
    return true;
  }

  return { sync, clear };
}

/** @type {ReturnType<typeof createCropController> | null} */
let drawerCrop = null;
/** @type {ReturnType<typeof createCropController> | null} */
let page5Crop = null;
const p5CropState = { zoom: 1, cx: 0.5, cy: 0.5, src: "" };

/**
 * Determine the connected screen's stock Page 5 target resolution.
 * Prefers the live `A5 41 14` hardware query (`device.page5`), falling back to build string
 * (Sep 6 2026 = 320×320 square; Nov 11 2026+ = 480×360 full screen).
 * @returns {{ width: number, height: number, detected: boolean }}
 */
function page5Size() {
  const dev = S.status && S.status.device;
  const p5 = dev && dev.page5;
  if (p5 && Number(p5.width) > 0 && Number(p5.height) > 0) {
    return { width: Math.round(Number(p5.width)), height: Math.round(Number(p5.height)), detected: true };
  }
  const build = String((dev && dev.build) || "");
  if (/Sep\s+6\s+2026/i.test(build)) return { width: 320, height: 320, detected: true };
  if (/Nov\s+11\s+2026/i.test(build)) return { width: 480, height: 360, detected: true };
  return { width: 480, height: 360, detected: false };
}

function syncPage5Layout() {
  const { width, height } = page5Size();
  const full = width === 480 && height === 360;
  const label = full ? `${width}×${height} 全屏` : `${width}×${height}`;
  const bezel = $("#p5-bezel");
  const mirror = $("#p5-mirror");
  if (bezel) bezel.classList.toggle("wide", width > height);
  if (mirror) mirror.style.aspectRatio = `${width} / ${height}`;
  const desc = $("#p5-desc");
  if (desc) {
    desc.textContent = `写入键盘外置闪存（${label}），断连电脑或 2.4G / 蓝牙无线模式下也能在原厂 Page 5 流畅循环播放。支持 GIF / WebP / APNG / MP4 / WebM / MOV / 静图（自动封装为静图或 2–256 帧动图；写入会覆盖原厂 Page 5）。`;
  }
  const coverOpt = $("#p5-fit-cover");
  if (coverOpt) coverOpt.textContent = `填满裁切（${width}×${height}）`;
  const hint = $("#p5-crop-hint");
  if (hint && ($("#p5-fit")?.value || "cover") !== "contain") {
    hint.textContent = `${width}×${height}：拖动调整位置，滚轮缩放，双击重置`;
  }
}

function ensureDrawerCrop() {
  if (drawerCrop) return drawerCrop;
  drawerCrop = createCropController({
    stageEl: $("#d-crop-stage"),
    barEl: $("#d-crop-bar"),
    sliderEl: /** @type {HTMLInputElement} */ ($("#d-crop-zoom")),
    valEl: $("#d-crop-val"),
    resetEl: /** @type {HTMLButtonElement} */ ($("#d-crop-reset")),
    hintEl: $("#d-crop-hint"),
    mode: "drawer",
    onChange: ({ zoom, cx, cy, switchToCover }) => {
      const d = S.drawer;
      if (!d) return;
      if (switchToCover && d.options.fit === "contain") {
        delete d.options.fit;
        renderOptions();
      }
      if (Math.abs(zoom - 1) < 0.005) delete d.options.zoom;
      else d.options.zoom = fmtCrop(zoom, 2);
      if (Math.abs(cx - 0.5) < 0.002) delete d.options.cx;
      else d.options.cx = fmtCrop(cx, 3);
      if (Math.abs(cy - 0.5) < 0.002) delete d.options.cy;
      else d.options.cy = fmtCrop(cy, 3);
      $("#d-entry").textContent = currentEntry();
    },
    onError: () => {
      $("#d-crop-stage")?.classList.add("hidden");
      $("#d-crop-bar")?.classList.add("hidden");
      renderServerDrawerPreview(true);
    },
  });
  return drawerCrop;
}

function ensurePage5Crop() {
  if (page5Crop) return page5Crop;
  page5Crop = createCropController({
    stageEl: $("#p5-crop-stage"),
    barEl: $("#p5-crop-bar"),
    sliderEl: /** @type {HTMLInputElement} */ ($("#p5-crop-zoom")),
    valEl: $("#p5-crop-val"),
    resetEl: /** @type {HTMLButtonElement} */ ($("#p5-crop-reset")),
    hintEl: $("#p5-crop-hint"),
    mode: "page5",
    onChange: ({ zoom, cx, cy, switchToCover }) => {
      p5CropState.zoom = zoom;
      p5CropState.cx = cx;
      p5CropState.cy = cy;
      if (switchToCover) {
        const fitEl = /** @type {HTMLSelectElement | null} */ ($("#p5-fit"));
        if (fitEl && fitEl.value === "contain") fitEl.value = "cover";
      }
    },
    onError: () => {
      $("#p5-crop-wrap")?.classList.add("hidden");
    },
  });
  return page5Crop;
}

function syncPage5Crop(resetIfChanged = false) {
  const wrap = $("#p5-crop-wrap");
  if (!wrap) return;
  const pathVal = ($("#p5-path").value || "").trim();
  if (resetIfChanged && pathVal !== p5CropState.src) {
    p5CropState.zoom = 1;
    p5CropState.cx = 0.5;
    p5CropState.cy = 0.5;
  }
  p5CropState.src = pathVal;
  if (!pathVal || !localMediaUrl(pathVal)) {
    wrap.classList.add("hidden");
    if (page5Crop) page5Crop.clear();
    return;
  }
  const ok = ensurePage5Crop().sync({
    src: pathVal,
    full: true,
    fit: $("#p5-fit").value || "cover",
    pill: false,
    speed: Number($("#p5-speed").value) || 1,
    zoom: p5CropState.zoom,
    cx: p5CropState.cx,
    cy: p5CropState.cy,
  });
  wrap.classList.toggle("hidden", !ok);
}

function syncDrawerVariants() {
  const d = S.drawer, host = $("#d-variants");
  if (!d || !host || host.classList.contains("hidden")) return;
  const active = activeVariantIndex(d.options, d.widget);
  host.querySelectorAll("button").forEach((button, i) => {
    button.classList.toggle("active", i === active);
    button.setAttribute("aria-pressed", String(i === active));
  });
}

function renderDrawerVariants() {
  const host = $("#d-variants");
  const d = S.drawer;
  if (!host || !d) return;
  const variants = Array.isArray(d.widget.variants) ? d.widget.variants : [];
  // Only show a separate preset bar in the drawer for combo presets (multi-key or not already a single option control).
  const variantKeys = new Set(variants.flatMap(v => Object.keys(v.options || {})));
  const isSingleOptionMatch = variantKeys.size === 1 && (d.widget.options || []).some(o =>
    (o.type === "select" || o.type === "bool") && variantKeys.has(o.key)
  );
  if (variants.length < 2 || isSingleOptionMatch) {
    host.classList.add("hidden");
    host.replaceChildren();
    return;
  }
  const seg = el("div", "seg");
  variants.forEach(v => {
    const b = el("button", "pill", v.label);
    b.type = "button";
    b.onclick = () => {
      d.options = applyVariantOptions(d.options || {}, v, d.widget);
      renderOptions();
      updateDrawerPreview();
    };
    seg.append(b);
  });
  host.classList.remove("hidden");
  host.replaceChildren(el("div", "lbl", "风格预设"), seg);
}

function renderOptions() {
  const d = S.drawer, form = $("#d-options");
  syncDrawerVariants();
  const { rows } = buildOptionRows({
    options: d.widget.options,
    editor: mediaEditor(d.widget),
    values: d.options,
    idPrefix: "option-",
    inline: false,
    onChange: (opt, val) => {
      setOptionValue(d.options, opt, val);
      syncDrawerVariants();
      updateDrawerPreview();
    },
  });
  form.replaceChildren(...rows);
  if (typeof pageServices !== "undefined") pageServices.mount("drawer-service", d.widget);
}

let drawerPreviewTimer = null;
function currentEntry() { return joinEntry(S.drawer.name, S.drawer.options); }
function renderServerDrawerPreview(now = false) {
  const d = S.drawer;
  if (!d) return;
  const entry = currentEntry();
  clearTimeout(drawerPreviewTimer);
  drawerPreviewTimer = setTimeout(() => {
    const img = $("#d-preview");
    img.classList.remove("ready");
    $("#d-loading").classList.remove("done");
    img.onload = () => img.classList.add("ready");
    img.onerror = () => { img.classList.add("ready"); $("#d-loading").classList.add("done"); };
    img.src = previewUrl(entry, d.label, 480);
  }, now ? 0 : 350);
}
function updateDrawerPreview(now = false) {
  const d = S.drawer;
  if (!d) return;
  const entry = currentEntry();
  $("#d-entry").textContent = entry;
  const editor = mediaEditor(d.widget);
  const src = String(d.options.src || "").trim();
  const stageEl = $("#d-crop-stage"), barEl = $("#d-crop-bar");
  if (editor && localMediaUrl(src) && (editor === "media" || !VIDEO_PATH_RE.test(src))) {
    clearTimeout(drawerPreviewTimer);
    const ok = ensureDrawerCrop().sync({
      src,
      full: d.options.full === "1",
      fit: d.options.fit === "contain" ? "contain" : "cover",
      pill: d.options.pill !== "0",
      label: d.label,
      speed: Number(d.options.speed) || 1,
      zoom: d.options.zoom,
      cx: d.options.cx,
      cy: d.options.cy,
    });
    if (ok) {
      stageEl?.classList.remove("hidden");
      barEl?.classList.remove("hidden");
      $("#d-loading")?.classList.add("done");
      return;
    }
  }
  if (drawerCrop) drawerCrop.clear();
  stageEl?.classList.add("hidden");
  barEl?.classList.add("hidden");
  renderServerDrawerPreview(now);
}

async function drawerPrimary() {
  const d = S.drawer;
  const editor = mediaEditor(d.widget);
  if (editor && !String(d.options.src || "").trim()) {
    const picked = await pickEditorSource(editor);
    if (picked && S.drawer === d) {
      d.options.src = picked;
      renderOptions();
      updateDrawerPreview(true);
    }
    return;
  }
  const entry = currentEntry();
  if (d.mode === "edit") {
    if (await setPagesFrom(api("POST", "/api/pages/replace", { index: d.index, entry }), `${d.label} 已保存`)) closeDrawer();
  } else {
    const pos = d.insertPosition != null ? Math.min(d.insertPosition, S.pages.length) : S.pages.length;
    const body = d.insertPosition != null ? { entry, position: pos } : { entry };
    if (await setPagesFrom(api("POST", "/api/pages/add", body), `已添加到 ${labelOf(pos)}`)) closeDrawer();
  }
}

// --- persistent stock Page 5 media upload modal (<dialog>) -----------------------------------------------
function syncPage5VideoRow() {
  const input = $("#p5-path");
  const pathVal = (input.value || "").trim();
  input.title = pathVal;
  $("#p5-video-row").classList.toggle("hidden", !VIDEO_PATH_RE.test(pathVal));
}

function setPage5Busy(busy) {
  S.page5Busy = busy;
  const dlg = $("#page5-dialog");
  if (dlg) dlg.setAttribute("closedby", busy ? "none" : "any");
  for (const id of ["#p5-path", "#p5-pick", "#p5-fit", "#p5-speed", "#p5-fps", "#p5-quality",
                    "#p5-start", "#p5-duration", "#p5-crop-zoom", "#p5-crop-reset", "#p5-submit", "#p5-cancel", "#p5-x"]) {
    const node = $(id);
    if (node) node.disabled = busy;
  }
  const submit = $("#p5-submit");
  if (submit) submit.textContent = busy ? "正在写入闪存…" : "开始写入 Page 5";
}

function renderPage5Progress(evt) {
  const wrap = $("#p5-progress"), bar = $("#p5-bar"), fill = $("#p5-fill");
  const txt = $("#p5-progress-text"), pctEl = $("#p5-progress-pct");
  const st = $("#p5-status");
  if (!wrap || !evt) return;
  if (evt.state === "preparing" || evt.state === "uploading") {
    wrap.classList.remove("hidden");
    const pct = Math.max(0, Math.min(100, Number(evt.percent) || 0));
    fill.style.width = `${pct}%`;
    bar.setAttribute("aria-valuenow", String(pct));
    txt.textContent = evt.message || (evt.state === "preparing" ? "正在解码并准备写入…" : "正在写入键盘 Page 5 闪存…");
    pctEl.textContent = `${pct}%`;
  } else if (evt.state === "done") {
    wrap.classList.remove("hidden");
    fill.style.width = "100%";
    bar.setAttribute("aria-valuenow", "100");
    txt.textContent = evt.message || "Page 5 传输完成";
    pctEl.textContent = "100%";
    if (st && evt.result) {
      const r = evt.result;
      const kb = (Number(r.bytes) || 0) / 1024;
      const sizeText = kb >= 1024 ? `${(kb / 1024).toFixed(2)} MB` : `${kb.toFixed(1)} KB`;
      const detail = r.mode === "animated"
        ? `动图（${r.frames} 帧 · ${((r.duration_ms || 0) / 1000).toFixed(1)} 秒 · ${r.width}×${r.height} · 画质 ${r.quality} · ${sizeText}${r.clipped ? " · 已截取片段" : ""}）`
        : `静图（${r.width}×${r.height} · ${sizeText}）`;
      st.textContent = `${detail}。请转到 Page 5 查看。若只有此页白屏，请先断电重启键盘，无需重复写入。`;
      st.className = "p5-status ok";
    }
  } else if (evt.state === "error") {
    wrap.classList.add("hidden");
    if (st) {
      st.textContent = `写入失败：${evt.error || evt.message || "未知错误"}`;
      st.className = "p5-status err";
    }
  }
}

function openPage5Dialog(preset = {}) {
  const dlg = $("#page5-dialog");
  if (!dlg || S.page5Busy) return;
  $("#p5-path").value = preset.path || "";
  $("#p5-fit").value = preset.fit === "contain" ? "contain" : "cover";
  const speed = String(preset.speed || "1");
  $("#p5-speed").value = ["0.5", "1", "1.5", "2"].includes(speed) ? speed : "1";
  const fps = preset.fps ? String(preset.fps) : "";
  $("#p5-fps").value = ["", "10", "15", "20", "25"].includes(fps) ? fps : "";
  $("#p5-quality").value = String(preset.quality || 85);
  $("#p5-start").value = "0";
  $("#p5-duration").value = "15";
  p5CropState.src = preset.path || "";
  p5CropState.zoom = parseCropFloat(preset.zoom, 1, 1, 4);
  p5CropState.cx = parseCropFloat(preset.cx, 0.5, 0, 1);
  p5CropState.cy = parseCropFloat(preset.cy, 0.5, 0, 1);
  $("#p5-progress").classList.add("hidden");
  const st = $("#p5-status");
  st.textContent = "";
  st.className = "p5-status dim hidden";
  syncPage5Layout();
  syncPage5VideoRow();
  setPage5Busy(false);
  syncPage5Crop(false);
  if (!dlg.open) dlg.showModal();
  const pathInput = $("#p5-path");
  if (pathInput && pathInput.value) requestAnimationFrame(() => { pathInput.scrollLeft = pathInput.scrollWidth; });
}

async function submitPage5Upload() {
  if (S.page5Busy) return;
  const pathVal = ($("#p5-path").value || "").trim();
  const st = $("#p5-status");
  if (!pathVal) {
    st.textContent = "请先选择要写入的动图、视频或图片文件";
    st.className = "p5-status err";
    $("#p5-path").focus();
    return;
  }
  const quality = Math.max(30, Math.min(95, Math.round(Number($("#p5-quality").value) || 85)));
  const payload = {
    path: pathVal,
    fit: $("#p5-fit").value || "cover",
    speed: Number($("#p5-speed").value) || 1,
    quality,
    max_frames: 256,
    zoom: Number(fmtCrop(p5CropState.zoom, 3)),
    cx: Number(fmtCrop(p5CropState.cx, 4)),
    cy: Number(fmtCrop(p5CropState.cy, 4)),
  };
  const fpsVal = Number($("#p5-fps").value);
  if (fpsVal > 0) payload.max_fps = fpsVal;
  if (VIDEO_PATH_RE.test(pathVal)) {
    payload.start_s = Math.max(0, Number($("#p5-start").value) || 0);
    payload.max_duration_s = Math.max(1, Math.min(30, Number($("#p5-duration").value) || 15));
  }
  st.className = "p5-status dim hidden";
  setPage5Busy(true);
  renderPage5Progress({ state: "preparing", percent: 0, message: "正在解码并准备写入 Page 5…" });
  try {
    const res = await api("POST", "/api/screen/page5", payload);
    renderPage5Progress({ state: "done", percent: 100, result: res });
    toast("Page 5 传输完成");
  } catch (err) {
    const msg = (err instanceof Error ? err.message : String(err)).replace(/^写入键盘 Page 5 失败：/, "");
    renderPage5Progress({ state: "error", error: msg });
  } finally {
    setPage5Busy(false);
  }
}

function wirePage5Dialog() {
  const dlg = $("#page5-dialog");
  if (!dlg) return;
  const tryClose = () => { if (!S.page5Busy && dlg.open) dlg.close("cancel"); };
  $("#p5-x").onclick = tryClose;
  $("#p5-cancel").onclick = tryClose;
  $("#p5-submit").onclick = () => submitPage5Upload();
  $("#p5-path").oninput = () => { syncPage5VideoRow(); syncPage5Crop(true); };
  $("#p5-fit").onchange = () => syncPage5Crop(false);
  $("#p5-speed").onchange = () => syncPage5Crop(false);
  $("#p5-pick").onclick = async () => {
    const picked = window.neos.pickMedia ? await window.neos.pickMedia() : await window.neos.pickImage();
    if (picked) {
      const pathInput = $("#p5-path");
      pathInput.value = picked;
      syncPage5VideoRow();
      syncPage5Crop(true);
      requestAnimationFrame(() => { pathInput.scrollLeft = pathInput.scrollWidth; });
    }
  };
  dlg.addEventListener("cancel", e => {
    if (S.page5Busy) e.preventDefault();
  });
  dlg.addEventListener("close", () => {
    dlg.returnValue = "";
    if (page5Crop) page5Crop.clear();
  });
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const outside = (e, node) => {
      const r = node.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    dlg.addEventListener("pointerdown", e => { pressedOutside = !S.page5Busy && outside(e, dlg); });
    dlg.addEventListener("pointerup", e => { if (pressedOutside && !S.page5Busy && outside(e, dlg)) dlg.close("backdrop"); });
  }
}

function formatBytesMb(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0.0 MB";
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatSpeed(bytesPerSecond) {
  if (!Number.isFinite(bytesPerSecond) || bytesPerSecond <= 0) return "";
  if (bytesPerSecond >= 1024 * 1024) return `${(bytesPerSecond / (1024 * 1024)).toFixed(1)} MB/s`;
  return `${Math.max(1, Math.round(bytesPerSecond / 1024))} KB/s`;
}

let updateHighlightTimer = null;
function jumpToUpdateSection() {
  showView("settings");
  selectSettings("updates");
  const sec = $("#s-update");
  if (!sec) return;
  sec.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "center" });
  sec.classList.add("update-highlight");
  clearTimeout(updateHighlightTimer);
  updateHighlightTimer = setTimeout(() => sec.classList.remove("update-highlight"), 1800);
}

function currentUpdateChannel() {
  const ch = (S.appSettings && S.appSettings.updateChannel) || (S.info && S.info.updateChannel);
  return ch === "beta" ? "beta" : "stable";
}

function currentUpdateSource() {
  const src = (S.appSettings && S.appSettings.updateSource) || (S.info && S.info.updateSource);
  return src === "mirror" || src === "github" ? src : "auto";
}

function renderUpdateChannelControls() {
  const wrap = $("#s-update-channel");
  if (!wrap) return;
  const ch = currentUpdateChannel();
  const busy = !!(S.updateProgress && S.updateProgress.active);
  for (const btn of $$("#s-update-channel button[data-channel]")) {
    const active = btn.dataset.channel === ch;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-checked", String(active));
    btn.disabled = busy;
  }
  const desc = $("#s-update-channel-desc");
  if (desc) {
    const autoHint = S.appSettings && S.appSettings.updateChannelAuto && ch === "beta"
      ? "（当前因测试版自动跟随）"
      : "";
    desc.textContent = `正式版优先稳定；测试版可抢先体验新功能${autoHint}`;
  }
}

function renderUpdateSourceControls() {
  const wrap = $("#s-update-source");
  if (!wrap) return;
  const src = currentUpdateSource();
  const busy = !!(S.updateProgress && S.updateProgress.active);
  for (const btn of $$("#s-update-source button[data-source]")) {
    const active = btn.dataset.source === src;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-checked", String(active));
    btn.disabled = busy;
  }
  const desc = $("#s-update-source-desc");
  if (desc) {
    const resolved = S.updateInfo && S.updateInfo.resolvedSource;
    if (src === "mirror") {
      desc.textContent = "始终通过国内镜像源检查与下载";
    } else if (src === "github") {
      desc.textContent = "仅直连 GitHub 官方 Releases";
    } else {
      const activeHint = resolved === "mirror" ? "（当前已切至国内镜像）" : "";
      desc.textContent = `优先 GitHub，受阻时自动切国内镜像${activeHint}`;
    }
  }
}

function renderUpdateState(info) {
  if (info !== undefined) S.updateInfo = info;
  const u = S.updateInfo;
  const p = S.updateProgress;
  const busy = !!(p && p.active);
  const ver = (u && u.current) || (S.info && S.info.version) || "—";
  const currentIsPre = (u && typeof u.currentIsPrerelease === "boolean")
    ? u.currentIsPrerelease
    : !!(S.info && S.info.isPrerelease) || /-[0-9A-Za-z]/.test(String(ver));
  const channel = (u && u.channel) || currentUpdateChannel();
  const hasUpdate = !!(u && u.hasUpdate);
  const isPreUpdate = !!(u && u.isPrerelease);
  const badge = $("#nav-update-badge");
  if (badge) {
    badge.classList.toggle("hidden", !hasUpdate && !busy);
    if (busy && p.state === "downloading") badge.textContent = p.total > 0 ? `${Math.round(p.percent || 0)}%` : "下载中";
    else if (busy && (p.state === "verifying" || p.state === "installing")) badge.textContent = "更新中";
    else if (hasUpdate && u.latest) badge.textContent = isPreUpdate ? "测试" : `v${u.latest}`;
    else badge.textContent = "新";
  }
  const tbBtn = $("#tb-update"), tbTxt = $("#tb-update-text");
  if (tbBtn && tbTxt) {
    tbBtn.classList.toggle("hidden", !hasUpdate && !busy);
    if (busy && p.state === "downloading") {
      tbTxt.textContent = p.total > 0 ? `正在下载更新 ${Math.round(p.percent || 0)}%` : "正在下载更新…";
      tbBtn.title = "正在下载新版本，点击查看进度";
    } else if (busy && (p.state === "verifying" || p.state === "installing")) {
      tbTxt.textContent = "正在安装更新…";
      tbBtn.title = "正在校验并安装更新";
    } else if (hasUpdate && u.latest) {
      const kind = isPreUpdate ? "测试版" : "新版本";
      tbTxt.textContent = `发现${kind} v${u.latest}`;
      tbBtn.title = `当前 v${ver}，检测到${kind} v${u.latest}，点击前往更新`;
    }
  }
  renderUpdateChannelControls();
  renderUpdateSourceControls();
  const vEl = $("#s-version");
  if (!vEl) return;
  vEl.textContent = `v${ver}`;
  const vCh = $("#s-version-channel");
  if (vCh) vCh.classList.toggle("hidden", !currentIsPre);
  const st = $("#s-update-status"), chk = $("#s-check-update"), inst = $("#s-install-update");
  const cancelBtn = $("#s-cancel-update"), dl = $("#s-download-update"), rn = $("#s-release-notes"), notes = $("#s-update-notes");
  if (chk) chk.disabled = busy;
  const sourcePref = currentUpdateSource();
  const viaMirror = !!(u && u.resolvedSource === "mirror");
  const sourceSuffix = viaMirror ? " · 国内镜像源" : "";
  if (!u) {
    const srcText = sourcePref === "mirror"
      ? "国内镜像"
      : (sourcePref === "github" ? "GitHub" : "自动源");
    st.textContent = channel === "beta"
      ? `测试版通道 · ${srcText}`
      : `正式版通道 · ${srcText}`;
    inst.classList.add("hidden"); cancelBtn.classList.add("hidden");
    dl.classList.add("hidden"); rn.classList.add("hidden"); notes.classList.add("hidden");
    return;
  }
  if (u.error) {
    st.textContent = `检查失败：${u.error}`;
    inst.classList.add("hidden"); cancelBtn.classList.add("hidden");
    dl.classList.add("hidden"); rn.classList.remove("hidden"); notes.classList.add("hidden");
    return;
  }
  if (u.hasUpdate) {
    const sizeHint = u.assetSize ? ` · ${formatBytesMb(u.assetSize)}` : "";
    const targetKind = isPreUpdate ? "测试版" : (currentIsPre ? "正式版" : "新版本");
    st.textContent = `发现${targetKind} v${u.latest}（当前 v${u.current}）${u.assetName ? ` · ${u.assetName}${sizeHint}` : ""}${sourceSuffix}`;
    if (u.autoUpdateKind === "modules") st.textContent = `发现${targetKind} v${u.latest}，仅下载有变化的组件${sourceSuffix}`;
    const canAuto = !!u.canAutoUpdate;
    inst.textContent = isPreUpdate ? "更新至测试版并重启" : (currentIsPre ? "升级至正式版并重启" : "一键更新并重启");
    inst.classList.toggle("hidden", !canAuto || busy);
    cancelBtn.classList.toggle("hidden", !(busy && p.state === "downloading"));
    dl.textContent = canAuto ? "浏览器下载" : (isPreUpdate ? "下载测试版" : "下载新版本");
    dl.classList.toggle("primary", !canAuto);
    dl.classList.toggle("ghost", canAuto);
    dl.classList.toggle("hidden", !u.downloadUrl || busy);
    rn.classList.remove("hidden");
    const rawLines = (u.notes || "").split(/\r?\n/).map(l => l.trim()).filter(Boolean);
    const bulletLines = rawLines.filter(l => /^[-*•]\s+/.test(l));
    const summary = (bulletLines.length ? bulletLines : rawLines).slice(0, 4).join("\n");
    if (summary) { notes.textContent = summary; notes.classList.remove("hidden"); }
    else notes.classList.add("hidden");
  } else if (u.aheadOfStable) {
    st.textContent = `当前运行测试版 v${u.current}（正式版通道最新为 v${u.latest}）；将在更高正式版发布后自动更新${sourceSuffix}`;
    inst.classList.add("hidden"); cancelBtn.classList.add("hidden");
    dl.textContent = "浏览器下载正式版";
    dl.classList.remove("primary");
    dl.classList.add("ghost");
    dl.classList.toggle("hidden", !u.downloadUrl || busy);
    rn.classList.remove("hidden");
    notes.classList.add("hidden");
  } else if (u.assetMissingForArch) {
    st.textContent = `远端已有 v${u.latest}，但尚未提供当前架构（${u.arch || "unknown"}）安装包${sourceSuffix}`;
    inst.classList.add("hidden"); cancelBtn.classList.add("hidden");
    dl.classList.add("hidden"); rn.classList.remove("hidden"); notes.classList.add("hidden");
  } else {
    st.textContent = channel === "beta"
      ? (currentIsPre ? `已是最新测试版（v${u.current}${sourceSuffix}）` : `已是最新版本（v${u.current}，测试版通道暂无更新${sourceSuffix}）`)
      : `已是最新正式版（v${u.current}${sourceSuffix}）`;
    inst.classList.add("hidden"); cancelBtn.classList.add("hidden");
    dl.classList.add("hidden"); rn.classList.remove("hidden"); notes.classList.add("hidden");
  }
}

function renderUpdateProgress(prog) {
  if (prog) S.updateProgress = prog;
  const p = S.updateProgress;
  const wrap = $("#s-update-progress"), bar = $("#s-update-bar"), fill = $("#s-update-fill");
  const txt = $("#s-update-text"), pctEl = $("#s-update-pct");
  if (!wrap) return;
  if (!p || p.state === "idle") {
    wrap.classList.add("hidden");
    renderUpdateState();
    return;
  }
  const showBar = p.active || p.state === "error" || p.state === "cancelled";
  wrap.classList.toggle("hidden", !showBar);
  const pct = Math.max(0, Math.min(100, Number(p.percent) || 0));
  const indeterminate = p.state === "downloading" && !(p.total > 0);
  fill.style.width = `${indeterminate ? 0 : pct}%`;
  if (indeterminate) bar.removeAttribute("aria-valuenow");
  else bar.setAttribute("aria-valuenow", String(pct));
  if (p.state === "downloading") {
    const sizeDetail = p.total > 0
      ? `${formatBytesMb(p.transferred)} / ${formatBytesMb(p.total)}`
      : formatBytesMb(p.transferred);
    const speed = formatSpeed(p.bytesPerSecond);
    const detail = speed ? `${sizeDetail} · ${speed}` : sizeDetail;
    txt.textContent = `${p.message || "正在下载更新…"}（${detail}）`;
    pctEl.textContent = p.total > 0 ? `${pct}%` : "…";
  } else if (p.state === "verifying" || p.state === "installing") {
    txt.textContent = p.message || "正在安装更新…";
    pctEl.textContent = "100%";
  } else {
    txt.textContent = p.message || "";
    pctEl.textContent = p.state === "cancelled" ? "已取消" : "失败";
  }
  renderUpdateState();
}

async function runInAppUpdate() {
  if (!window.neos || !window.neos.installUpdate) return;
  const btn = $("#s-install-update");
  if (btn) btn.disabled = true;
  try {
    const res = await window.neos.installUpdate();
    if (res && !res.ok && !res.cancelled && res.error) {
      toast(`自动更新失败：${res.error}`, true);
    } else if (res && res.cancelled) {
      toast("已取消下载更新");
    }
  } finally {
    if (btn) btn.disabled = false;
    renderUpdateState();
  }
}

async function runUpdateCheck({ force = false, quiet = false } = {}) {
  if (!window.neos || !window.neos.checkUpdates) return null;
  const btn = $("#s-check-update");
  if (btn && !quiet) { btn.disabled = true; btn.textContent = "检查中…"; }
  try {
    const info = await window.neos.checkUpdates({ force });
    renderUpdateState(info);
    if (!quiet) {
      if (info.error) toast(`检查更新失败：${info.error}`, true);
      else if (info.hasUpdate) toast(`发现${info.isPrerelease ? "测试版" : "新版本"} v${info.latest}`);
      else if (info.aheadOfStable) toast(`当前测试版 v${info.current} 高于正式版 v${info.latest}，将在更高正式版发布后更新`);
      else if (info.assetMissingForArch) toast(`远端已有 v${info.latest}，但尚未发布当前架构（${info.arch || "unknown"}）安装包`);
      else toast(`当前已是最新版本 v${info.current}`);
    }
    return info;
  } finally {
    if (btn && !quiet) { btn.disabled = false; btn.textContent = "检查更新"; }
  }
}

// --- settings and log ------------------------------------------------------------------------------------
/** @type {Array<[PrivacyPane, string, string]>} */
const MAC_PERMISSIONS = [
  ["audio_capture", "系统音频采集", "采集系统输出音频，供需要实时音频数据的页面使用。"],
  ["input_monitoring", "输入监控", "识别音量旋钮和双旋钮的按下手势。"],
  ["accessibility", "辅助功能", "发送自定义快捷键，以及按需拦截媒体键。"],
  ["automation", "自动化", "系统媒体信息未启用时，从运行中的 Apple Music 或 Spotify 读取曲目。"],
];

const MAC_MEDIA_SOURCES = {
  "com.apple.Music": "Apple Music",
  "com.spotify.client": "Spotify",
};

let macGrantPollTimer = null;
function scheduleMacPermissionPoll() {
  if (macGrantPollTimer) clearInterval(macGrantPollTimer);
  let left = 20;
  macGrantPollTimer = setInterval(() => {
    left -= 1;
    if (left <= 0 || (S.view !== "settings" && !$("#mac-setup-dialog")?.open)) {
      clearInterval(macGrantPollTimer);
      macGrantPollTimer = null;
      return;
    }
    void probeMacPermissions();
  }, 1500);
}

/** @param {PrivacyPane} pane */
async function openMacPermissionGuide(pane) {
  if (typeof window.neos?.openPermissionGuide === "function") {
    const result = await window.neos.openPermissionGuide(pane);
    if (!result.ok) throw new Error(result.error);
    if (result.granted) {
      toast("权限已生效");
      void probeMacPermissions();
    } else {
      scheduleMacPermissionPoll();
    }
    return result;
  }
  if (typeof window.neos?.requestSystemPermission === "function") {
    const result = await window.neos.requestSystemPermission(pane);
    if (!result.ok) throw new Error(result.error);
    if (result.granted) {
      toast("权限已生效");
      void probeMacPermissions();
    } else {
      scheduleMacPermissionPoll();
    }
    return result;
  }
  const result = await window.neos.openSystemSettings(pane);
  if (!result.ok) throw new Error(result.error);
  return result;
}

/** @param {PrivacyPane} pane @param {string} title @param {{ request?: boolean }} [opts] */
function privacyButton(pane, title, { request = true } = {}) {
  const button = el("button", request ? "pill" : "pill ghost", title);
  button.type = "button";
  button.onclick = () => act(async () => {
    if (request) {
      await openMacPermissionGuide(pane);
      return;
    }
    const result = await window.neos.openSystemSettings(pane);
    if (!result.ok) throw new Error(result.error);
  });
  return button;
}

/** @param {string} key */
function isMacHintDismissed(key) {
  try { return localStorage.getItem(`neos75-mac-hint-${key}`) === "1"; } catch { return false; }
}
/** @param {string} key */
function dismissMacHint(key) {
  try { localStorage.setItem(`neos75-mac-hint-${key}`, "1"); } catch { /* ignore */ }
}

function macNeedsAttention(probe, providers) {
  if (!probe || !probe.helperReady) return false;
  const perms = probe.permissions || {};
  return perms.accessibility === false
    || perms.input_monitoring === false
    || providers?.audio?.state === "permission_denied";
}

function renderMacScreenHint() {
  const bar = $("#mac-screen-hint");
  if (!bar) return;
  if (window.neos?.platform !== "darwin" || !macProbe?.helperReady || S.info?.shots) {
    bar.classList.add("hidden");
    return;
  }
  const providers = S.status?.providers;

  /** @type {{ key: string, pane: PrivacyPane, warn?: boolean, text: string } | null} */
  let hint = null;
  if (providers?.audio?.state === "permission_denied" && !isMacHintDismissed("audio_capture")) {
    hint = {
      key: "audio_capture",
      pane: "audio_capture",
      warn: true,
      text: "「系统音频采集」未开启，当前页面无法获取实时音频数据。",
    };
  }

  if (!hint) {
    bar.classList.add("hidden");
    bar.replaceChildren();
    return;
  }
  bar.className = `mac-ctx-bar${hint.warn ? " warn" : ""}`;
  const copy = el("div", "mac-ctx-copy");
  copy.append(el("span", "mac-ctx-dot"), el("span", null, hint.text));
  const actions = el("div", "mac-ctx-actions");
  const openBtn = privacyButton(hint.pane, "开启权限", { request: true });
  const closeBtn = el("button", "pill ghost round", "×");
  closeBtn.type = "button";
  closeBtn.title = "不再提示";
  closeBtn.setAttribute("aria-label", "不再提示");
  closeBtn.onclick = () => {
    dismissMacHint(hint.key);
    renderMacScreenHint();
  };
  actions.append(openBtn, closeBtn);
  bar.replaceChildren(copy, actions);
}

function renderMacSetupDialog() {
  const dlg = /** @type {HTMLDialogElement | null} */ ($("#mac-setup-dialog"));
  const rowsWrap = $("#ms-rows");
  if (!dlg || !rowsWrap) return;
  const perms = macProbe?.permissions || {};
  const providers = S.status?.providers;
  const audioDenied = providers?.audio?.state === "permission_denied";
  const audioRunning = providers?.audio?.state === "running" || perms.audio_capture === true;

  /** @type {Array<{ pane: PrivacyPane, title: string, tag: string, desc: string, granted: boolean, autoOnUse?: boolean }>} */
  const items = [
    {
      pane: "accessibility",
      title: "自定义旋钮快捷键",
      tag: "辅助功能",
      desc: "旋钮触发自定义键盘快捷键，或按需拦截系统媒体键。",
      granted: perms.accessibility === true,
    },
    {
      pane: "input_monitoring",
      title: "音量旋钮与双旋钮按下手势",
      tag: "输入监控",
      desc: "在本机自定义音量旋钮旋转及双旋钮按压动作。",
      granted: perms.input_monitoring === true,
    },
    {
      pane: "audio_capture",
      title: "实时音频采集",
      tag: "系统音频采集",
      desc: "使用需要系统音频的页面时由系统自动提示，无需提前设置。",
      granted: audioRunning,
      autoOnUse: !audioRunning && !audioDenied,
    },
  ];

  rowsWrap.replaceChildren(...items.map(item => {
    const row = el("div", "ms-row");
    const info = el("div");
    const title = el("div", "ms-row-title");
    title.append(document.createTextNode(item.title), el("span", "chip", item.tag));
    info.append(title, el("div", "ms-row-desc", item.desc));
    let right;
    if (item.granted) {
      right = el("span", "ms-done-badge", "已开启 ✓");
    } else if (item.autoOnUse) {
      right = el("span", "chip", "使用时提示");
    } else {
      right = privacyButton(item.pane, "开启权限", { request: true });
    }
    row.append(info, right);
    return row;
  }));

  if (S.systemMedia) {
    const row = el("div", "ms-row");
    const info = el("div");
    const title = el("div", "ms-row-title");
    title.append(el("span", null, "系统媒体信息"), el("span", "chip", "可选"));
    info.append(title, el("div", "ms-row-desc", "读取所有播放器，一次启用即可，不必逐项授权。"));
    let right;
    if (S.systemMedia.installed) {
      right = el("span", "ms-done-badge", "已启用 ✓");
    } else {
      right = el("button", "pill", "启用");
      right.type = "button";
      right.onclick = () => act(async () => {
        S.systemMedia = await api("POST", "/api/media/system", {});
        if (S.systemMedia?.installed) toast("已启用系统媒体信息");
        renderMacSetupDialog();
        renderMacPermissions();
        void refreshMacProviders();
      });
    }
    row.append(info, right);
    rowsWrap.append(row);
  }
}

function openMacSetupDialog() {
  const dlg = /** @type {HTMLDialogElement | null} */ ($("#mac-setup-dialog"));
  if (!dlg || window.neos?.platform !== "darwin") return;
  renderMacSetupDialog();
  if (!dlg.open) dlg.showModal();
}

async function finishMacOnboarding() {
  const dlg = /** @type {HTMLDialogElement | null} */ ($("#mac-setup-dialog"));
  if (dlg?.open) dlg.close();
  if (S.appSettings && !S.appSettings.macOnboardingDone) {
    try {
      S.appSettings = await window.neos.setAppSettings({ macOnboardingDone: true });
    } catch { /* ignore */ }
  }
}

function wireMacSetupDialog() {
  const dlg = /** @type {HTMLDialogElement | null} */ ($("#mac-setup-dialog"));
  if (!dlg) return;
  $("#ms-x").onclick = () => { void finishMacOnboarding(); };
  $("#ms-skip").onclick = () => { void finishMacOnboarding(); };
  $("#ms-start").onclick = () => { void finishMacOnboarding(); };
  dlg.addEventListener("cancel", () => { void finishMacOnboarding(); });
}

function macRuntimeState(pane, probe, providers) {
  const media = providers?.media, audio = providers?.audio;
  const states = { starting: "正在启动", switching: "正在切换输出设备", stopped: "已停止",
    permission_denied: "系统拒绝访问", device_error: "设备读取失败", unavailable: "服务不可用",
    unsupported: "当前系统不支持", not_running: "播放器未运行" };
  if (pane === "automation" && media?.state === "ok" && media.source) {
    return media.app || MAC_MEDIA_SOURCES[media.source] || media.source;
  }
  if (!probe.helperReady) return "Helper 未就绪";
  if (pane === "input_monitoring") return probe.knobHelper ? "屏幕旋钮固件转动免权限" : "旋钮监听不可用";
  if (pane === "accessibility") {
    if (probe.mainAccessibility === true && !probe.permissions?.accessibility)
      return "主程序已授权，Helper 未继承（请移除重加后重启）";
    return probe.permissions?.post_events ? "可发送快捷键" : "无法发送快捷键";
  }
  if (providers?.mac_helper_ready === false) return "服务未找到 Helper";
  if (pane === "automation") return states[media?.native_state] || "Apple Music / Spotify";
  if (!probe.coreAudioTapSupported) return "需要 macOS 14.2 或更高版本";
  if (audio?.state === "running") return "系统音频采集中";
  if (audio?.state === "idle") return "待机（按需启动）";
  return states[audio?.state] || audio?.state || "等待服务状态";
}

let macProbe = null, macProviderTimer = null, macProviderRequest = null;
function refreshMacProviders() {
  if (S.view !== "settings" || document.hidden || !S.base) return;
  if (macProviderRequest) return macProviderRequest;
  macProviderRequest = Promise.all([
    api("GET", "/api/status").then(status => {
      if (S.status) S.status.providers = status.providers;
      else S.status = status;
    }),
    api("GET", "/api/media/system").then(system => { S.systemMedia = system; }).catch(() => { /* macOS only */ }),
  ]).catch(() => {
    if (S.status) S.status.providers = null;
  }).finally(() => {
    macProviderRequest = null;
    renderMacPermissions();
  });
  return macProviderRequest;
}

function applyMacProbeUpdate(probe) {
  macProbe = probe;
  renderMacPermissions();
  renderMacScreenHint();
  renderMacSetupDialog();
  if (S.view === "knobs" && typeof renderKb === "function" && typeof KB !== "undefined" && KB.state) {
    renderKb();
  }
}

let macOnboardingChecked = false;
async function probeMacPermissions({ maybeOnboard = false } = {}) {
  if (window.neos?.platform !== "darwin") return;
  try {
    const probe = await window.neos.platformCapabilities();
    applyMacProbeUpdate(probe);
    if (maybeOnboard && !macOnboardingChecked) {
      macOnboardingChecked = true;
      const done = Boolean(S.appSettings?.macOnboardingDone);
      if (!done && !S.info?.shots && probe.helperReady) {
        const missing = probe.permissions?.accessibility === false || probe.permissions?.input_monitoring === false;
        if (missing) {
          setTimeout(() => { openMacSetupDialog(); }, 450);
        } else if (probe.permissions?.accessibility === true && probe.permissions?.input_monitoring === true) {
          void window.neos.setAppSettings({ macOnboardingDone: true }).then(s => { S.appSettings = s; }).catch(() => {});
        }
      }
    }
  } catch (e) {
    applyMacProbeUpdate({ platform: "darwin", helperReady: false, error: errMessage(e) });
  }
}

function renderMacPermissions() {
  renderMacScreenHint();
  const panel = $("#s-mac-panel");
  if (!macProbe || !panel) return;
  const providers = S.status?.providers;
  panel.classList.toggle("needs-attention", macNeedsAttention(macProbe, providers));
  if (S.view !== "settings") return;
  const list = $("#s-mac-perms");
  // Automation is only the Apple Music / Spotify fallback: hide it once the system source is installed,
  // and keep it out of the way while no such player is running or denied.
  const systemInstalled = S.systemMedia?.installed === true;
  const automationVisible = !systemInstalled
    && (providers?.media?.native_state === "permission_denied"
        || ["com.apple.Music", "com.spotify.client"].includes(providers?.media?.source || ""));
  for (const [pane, title, purpose] of MAC_PERMISSIONS) {
    let row = list.querySelector(`[data-pane="${pane}"]`);
    if (!row) {
      row = el("div", "mac-perm-row");
      row.dataset.pane = pane;
      const copy = el("div", null, title);
      copy.append(el("small", null, purpose));
      const states = el("div", "mac-states");
      states.append(el("span", "mac-state"), el("span", "mac-state"));
      const button = privacyButton(pane, "开启权限", { request: true });
      button.setAttribute("aria-label", `开启权限：${title}`);
      row.append(copy, states, button);
      list.append(row);
    }
    row.classList.toggle("hidden", pane === "automation" && !automationVisible);
    let permission = macProbe.permissions?.[pane];
    if (pane === "audio_capture" && providers?.audio?.state === "running") permission = true;
    if (pane === "audio_capture" && providers?.audio?.state === "permission_denied") permission = false;
    // Apple Events consent is per player. External now-playing data proves no native grant.
    if (pane === "automation" && providers?.media?.native_state === "permission_denied") permission = false;
    if (pane === "automation" && providers?.media?.native_state === "ok" &&
        ["com.apple.Music", "com.spotify.client"].includes(providers.media.source)) permission = true;
    const label = permission === true ? "已授权" : permission === false ? "未授权"
      : macProbe.helperReady && (pane === "automation" || permission === "prompt_on_use") ? "首次使用时由系统提示" : "状态未知";
    const [system, runtime] = row.querySelectorAll(".mac-state");
    system.className = "mac-state" + (permission === true ? " good" : permission === false ? " warn" : "");
    const grant = `系统 · ${label}${pane === "automation" && typeof permission === "boolean" ? "（对应播放器）" : ""}`;
    const feature = `功能 · ${macRuntimeState(pane, macProbe, providers)}`;
    if (system.textContent !== grant) system.textContent = grant;
    if (runtime.textContent !== feature) runtime.textContent = feature;
    runtime.title = macProbe.error || "";
    const btn = row.children[row.children.length - 1];
    if (btn) {
      const wantGranted = permission === true;
      btn.className = wantGranted ? "pill ghost" : "pill";
      const btnText = wantGranted ? "查看设置" : "开启权限";
      if (btn.textContent !== btnText) btn.textContent = btnText;
      btn.setAttribute("aria-label", `${btnText}：${title}`);
      btn.onclick = () => act(async () => {
        if (!wantGranted) {
          await openMacPermissionGuide(pane);
          return;
        }
        const result = await window.neos.openSystemSettings(pane);
        if (!result.ok) throw new Error(result.error);
      });
    }
  }
  renderSystemMediaRow(providers);
}

/**
 * Optional system media source: reads every player through the packaged adapter, once enabled.
 * @param {Record<string, any> | undefined} providers
 */
function renderSystemMediaRow(providers) {
  const list = $("#s-mac-extra");
  if (!list) return;
  let row = /** @type {HTMLElement | null} */ (list.querySelector('[data-pane="system_media"]'));
  if (!row) {
    row = el("div", "mac-perm-row");
    row.dataset.pane = "system_media";
    const copy = el("div");
    const title = el("div", "mac-perm-title");
    title.append(el("span", null, "系统媒体信息"), el("span", "chip", "可选"));
    copy.append(title, el("small", null, "读取所有播放器的曲目与进度，启用后不必再按播放器授权。"));
    const states = el("div", "mac-states");
    states.append(el("span", "mac-state"), el("span", "mac-state"));
    const button = el("button", "pill", "启用");
    button.type = "button";
    row.append(copy, states, button);
    list.append(row);
  }
  const installed = S.systemMedia?.installed === true;
  const healthy = S.systemMedia?.healthy;
  const media = providers?.media;
  const [system, runtime] = /** @type {HTMLElement[]} */ ([...row.querySelectorAll(".mac-state")]);
  system.className = "mac-state" + (installed ? (healthy === false ? " warn" : " good") : "");
  system.textContent = installed
    ? (healthy === false ? "系统 · 已启用，自检未通过" : "系统 · 已启用")
    : "系统 · 未启用";
  runtime.textContent = installed
    ? (media?.state === "ok" && media.app ? `功能 · 正在读取「${media.app}」` : "功能 · 等待播放器")
    : "功能 · 回退 Apple Music / Spotify";
  runtime.title = S.systemMedia?.path || "";
  const button = /** @type {HTMLButtonElement} */ (row.children[row.children.length - 1]);
  button.className = installed ? "pill ghost" : "pill";
  button.textContent = installed ? "卸载" : "启用";
  button.setAttribute("aria-label", installed ? "卸载系统媒体信息" : "启用系统媒体信息");
  button.onclick = () => act(async () => {
    button.disabled = true;
    try {
      S.systemMedia = installed ? await api("DELETE", "/api/media/system") : await api("POST", "/api/media/system", {});
      toast(installed ? "已关闭系统媒体信息" : "已启用系统媒体信息");
      renderMacPermissions();
      void refreshMacProviders();
    } finally {
      button.disabled = false;
    }
  });
}

async function refreshMacPermissions({ retryDenied = false } = {}) {
  if (window.neos?.platform !== "darwin") return;
  $("#s-mac-panel").classList.remove("hidden");
  const refresh = $("#s-mac-refresh");
  if (refresh.disabled) return;
  refresh.disabled = true;
  refresh.textContent = "正在刷新…";
  let retriedAudio = false;
  try {
    const probe = await window.neos.platformCapabilities();
    macProbe = probe;
    if (retryDenied && S.base) {
      if (S.status?.providers?.audio?.state === "permission_denied") {
        retriedAudio = true;
        await api("POST", "/api/permissions/refresh", { pane: "audio_capture" }).catch(() => {});
      }
      if (probe?.permissions?.input_monitoring === true || probe?.permissions?.accessibility === true) {
        await api("POST", "/api/permissions/refresh", { pane: "input_monitoring" }).catch(() => {});
      }
    }
    await refreshMacProviders();
  } catch (e) { macProbe = { platform: "darwin", helperReady: false, error: errMessage(e) }; }
  finally {
    refresh.disabled = false;
    refresh.textContent = "刷新状态";
    applyMacProbeUpdate(macProbe);
    if (retriedAudio && S.view === "settings" && S.status?.providers?.audio?.state !== "running") {
      setTimeout(() => { void refreshMacProviders(); }, 600);
    }
  }
}

function setCapChip(node, text, tone = "", title = "") {
  if (!node) return;
  if (!text) {
    node.className = "chip hidden";
    node.textContent = "";
    node.title = "";
    return;
  }
  node.className = tone ? `chip ${tone}` : "chip";
  node.textContent = text;
  node.title = title;
}

function syncCapInput(input, value) {
  if (!input || document.activeElement === input) return;
  const text = String(value ?? "");
  if (input.value !== text) input.value = text;
  input.title = text;
}

function renderCapabilities() {
  const caps = S.capabilities || {};

  // Weather
  const weather = caps.weather;
  syncCapInput(/** @type {HTMLInputElement | null} */ ($("#cap-weather-city")), weather?.config?.city ?? "");
  if (weather?.state === "stale") setCapChip($("#cap-weather-state"), "使用缓存", "warn", weather.error || "");
  else if (weather?.state === "error") setCapChip($("#cap-weather-state"), "更新失败", "warn", weather.error || "");
  else if (weather?.state === "ready") setCapChip($("#cap-weather-state"), "已更新", "on");
  else setCapChip($("#cap-weather-state"), "");

  // Calendar (system calendar first, optional ICS URL & quiet local .ics fallback)
  const cal = caps.calendar;
  const calSrcRaw = cal?.config?.source;
  const calSrc = calSrcRaw === "system" || calSrcRaw === "ics" ? calSrcRaw : "auto";
  for (const btn of $$("#cap-calendar-source button[data-source]")) {
    const active = btn.dataset.source === calSrc;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-checked", String(active));
  }
  const icsBox = $("#cap-calendar-ics-box");
  if (icsBox) icsBox.classList.toggle("hidden", calSrc === "system");
  syncCapInput(/** @type {HTMLInputElement | null} */ ($("#cap-calendar-url")), cal?.config?.ics_url ?? "");
  const icsPath = String(cal?.config?.ics_path ?? "");
  syncCapInput(/** @type {HTMLInputElement | null} */ ($("#cap-calendar-path")), icsPath);
  const clearPathBtn = $("#cap-calendar-path-clear");
  if (clearPathBtn) clearPathBtn.classList.toggle("hidden", !icsPath);
  const localFold = /** @type {HTMLDetailsElement | null} */ ($("#cap-calendar-local-fold"));
  if (localFold && icsPath) localFold.open = true;

  const calDesc = $("#cap-calendar-desc");
  if (cal?.state === "permission_required") {
    setCapChip($("#cap-calendar-state"), "需日历权限", "warn", cal.error || "");
    if (calDesc) {
      calDesc.textContent = window.neos?.platform === "darwin"
        ? "请在系统「隐私与安全性 → 日历」中允许访问，或改用下方订阅链接。"
        : "系统未开放日历访问，可在下方填写订阅链接。";
    }
  } else if (cal?.state === "ready") {
    const backendLabel = cal.backend === "system" || calSrc === "system"
      ? "系统日历"
      : cal.backend === "ics_url" ? "订阅日历"
      : cal.backend === "ics_path" ? "本地文件"
      : "已连接";
    setCapChip($("#cap-calendar-state"), backendLabel, "on");
    if (calDesc) calDesc.textContent = "可读取电脑上的日历，也可添加订阅链接。";
  } else if (cal?.state === "stale") {
    setCapChip($("#cap-calendar-state"), "使用缓存", "warn", cal.error || "");
    if (calDesc) calDesc.textContent = "暂时无法刷新远端日历，当前显示最近一次缓存。";
  } else if (cal?.state === "error") {
    setCapChip($("#cap-calendar-state"), "读取失败", "warn", cal.error || "");
    if (calDesc) calDesc.textContent = cal.error ? `读取失败：${cal.error}` : "未能读取日历，请检查订阅链接或本机日历账号。";
  } else if (cal?.state === "empty") {
    setCapChip($("#cap-calendar-state"), calSrc === "system" ? "未检测到日历" : "", calSrc === "system" ? "warn" : "");
    if (calDesc) {
      calDesc.textContent = calSrc === "system"
        ? "未检测到系统日历，可切回「自动」并填写订阅链接。"
        : "未检测到系统日历，可在下方填写订阅链接。";
    }
  } else {
    setCapChip($("#cap-calendar-state"), "");
    if (calDesc) calDesc.textContent = "可读取电脑上的日历，也可添加订阅链接。";
  }

  // Lyrics
  const lyrics = caps.lyrics;
  const lyricsOnline = /** @type {HTMLInputElement | null} */ ($("#cap-lyrics-online"));
  if (lyricsOnline) lyricsOnline.checked = lyrics?.config?.online !== false;
  const lyricsDir = String(lyrics?.config?.lyrics_dir ?? "");
  syncCapInput(/** @type {HTMLInputElement | null} */ ($("#cap-lyrics-dir")), lyricsDir);
  const lyricsClear = $("#cap-lyrics-clear");
  if (lyricsClear) lyricsClear.classList.toggle("hidden", !lyricsDir);
  if (lyrics?.state === "ready") setCapChip($("#cap-lyrics-state"), "已就绪", "on");
  else if (lyrics?.state === "error") setCapChip($("#cap-lyrics-state"), "查词受限", "warn", lyrics.error || "");
  else setCapChip($("#cap-lyrics-state"), "");

  // Media history (default on, configurable TTL & manual clear)
  const history = caps.media_history;
  const historyEnabled = history ? Boolean(history.enabled ?? history.config?.enabled ?? true) : true;
  const historyCount = Number(history?.count ?? 0) || 0;
  const historyTtlRaw = history?.config?.ttl_hours;
  const historyTtl = typeof historyTtlRaw === "number" ? historyTtlRaw : 168;
  const historySwitch = /** @type {HTMLInputElement | null} */ ($("#cap-history-enabled"));
  if (historySwitch) historySwitch.checked = historyEnabled;
  if (!historyEnabled) {
    setCapChip($("#cap-history-state"), "已关闭", "", historyCount > 0 ? `已保留 ${historyCount} 条历史记录` : "");
  } else if (historyCount > 0) {
    setCapChip($("#cap-history-state"), `已缓存 ${historyCount} 条`, "on");
  } else {
    setCapChip($("#cap-history-state"), "");
  }
  for (const btn of /** @type {HTMLButtonElement[]} */ ($$("#cap-history-ttl button[data-ttl]"))) {
    const active = Number(btn.dataset.ttl) === historyTtl;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-checked", String(active));
    btn.disabled = !historyEnabled;
  }
  const historyClear = /** @type {HTMLButtonElement | null} */ ($("#cap-history-clear"));
  if (historyClear && historyClear.textContent !== "清空中…") {
    historyClear.disabled = historyCount <= 0;
  }

  // Typing cadence (opt-in, default off)
  const typing = caps.typing;
  const typingEnabled = Boolean(typing?.enabled ?? typing?.config?.enabled ?? false);
  const typingSwitch = /** @type {HTMLInputElement | null} */ ($("#cap-typing-enabled"));
  if (typingSwitch) typingSwitch.checked = typingEnabled;
  setCapChip($("#cap-typing-state"), typingEnabled ? "已开启" : "", typingEnabled ? "on" : "");
}

async function loadCapabilities() {
  if (!S.base) {
    renderCapabilities();
    return S.capabilities;
  }
  const data = await api("GET", "/api/capabilities").catch(() => null);
  if (data && Array.isArray(data.capabilities)) {
    /** @type {Record<string, any>} */
    const next = {};
    for (const item of data.capabilities) {
      if (item && typeof item.name === "string") next[item.name] = item;
    }
    S.capabilities = next;
  }
  renderCapabilities();
  return S.capabilities;
}

async function saveCapability(name, changes, done = "已保存") {
  const res = await act(() => api("PUT", `/api/capabilities/${encodeURIComponent(name)}`, changes), done);
  if (res && typeof res === "object") {
    S.capabilities[name] = res;
  }
  renderCapabilities();
  return res;
}

async function runCapabilityPost(name, verb, btnSelector, { busy, idle, done, reenable = true }) {
  const btn = /** @type {HTMLButtonElement | null} */ ($(btnSelector));
  if (btn && btn.disabled) return null;
  if (btn) { btn.disabled = true; btn.textContent = busy; }
  try {
    const res = await act(() => api("POST", `/api/capabilities/${encodeURIComponent(name)}/${verb}`), done);
    if (res && typeof res === "object") S.capabilities[name] = res;
    return res;
  } finally {
    if (btn) {
      if (reenable) btn.disabled = false;
      btn.textContent = idle;
    }
    renderCapabilities();
  }
}

const refreshCapability = (name, btnSelector, label) =>
  runCapabilityPost(name, "refresh", btnSelector, { busy: "刷新中…", idle: "立即刷新", done: `已刷新${label}` });

const clearCapability = (name, btnSelector, label) =>
  runCapabilityPost(name, "clear", btnSelector, { busy: "清空中…", idle: "清空历史", done: `已清空${label}`, reenable: false });

function wireCapabilities() {
  const onEnter = (input, fn) => {
    if (!input) return;
    input.onkeydown = e => {
      if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); void fn(); }
    };
  };
  const wireText = (inputSel, saveSel, name, field, done) => {
    const input = /** @type {HTMLInputElement | null} */ ($(inputSel));
    const saveBtn = /** @type {HTMLButtonElement | null} */ ($(saveSel));
    const commit = () => input ? saveCapability(name, { [field]: input.value.trim() }, done) : Promise.resolve(null);
    if (saveBtn) saveBtn.onclick = () => { void commit(); };
    onEnter(input, commit);
    return input;
  };
  const wirePath = (inputSel, pickSel, clearSel, name, field, pickFn, setMsg, clearMsg) => {
    const input = /** @type {HTMLInputElement | null} */ ($(inputSel));
    const pick = /** @type {HTMLButtonElement | null} */ ($(pickSel));
    const clear = /** @type {HTMLButtonElement | null} */ ($(clearSel));
    const commit = v => saveCapability(name, { [field]: String(v || "").trim() }, v ? setMsg : clearMsg);
    if (input) {
      input.onchange = () => { void commit(input.value); };
      onEnter(input, () => commit(input.value));
    }
    if (pick) pick.onclick = async () => { const chosen = await pickFn(); if (chosen) await commit(chosen); };
    if (clear) clear.onclick = () => { void commit(""); };
  };
  const wireRefresh = (btnSel, input, name, field, label) => {
    const btn = /** @type {HTMLButtonElement | null} */ ($(btnSel));
    if (!btn) return;
    btn.onclick = async () => {
      const savedVal = String(S.capabilities[name]?.config?.[field] ?? "");
      if (input && input.value.trim() !== savedVal) {
        if (!await saveCapability(name, { [field]: input.value.trim() }, null)) return;
      }
      await refreshCapability(name, btnSel, label);
    };
  };
  const wireSwitch = (sel, name, field, onMsg, offMsg) => {
    const sw = /** @type {HTMLInputElement | null} */ ($(sel));
    if (sw) sw.onchange = () => { void saveCapability(name, { [field]: sw.checked }, sw.checked ? onMsg : offMsg); };
  };

  const weatherCity = wireText("#cap-weather-city", "#cap-weather-save", "weather", "city", "已保存默认城市");
  wireRefresh("#cap-weather-refresh", weatherCity, "weather", "city", "逐时天气");

  for (const btn of $$("#cap-calendar-source button[data-source]")) {
    btn.onclick = () => {
      const source = btn.dataset.source;
      if ((source === "auto" || source === "system" || source === "ics") && (S.capabilities.calendar?.config?.source || "auto") !== source) {
        void saveCapability("calendar", { source }, "已切换日历来源");
      }
    };
  }
  const calUrl = wireText("#cap-calendar-url", "#cap-calendar-url-save", "calendar", "ics_url", "已保存日历订阅链接");
  wirePath("#cap-calendar-path", "#cap-calendar-pick", "#cap-calendar-path-clear", "calendar", "ics_path",
    () => window.neos?.pickFile?.(["ics"]), "已设置本地日历文件", "已清除本地日历文件");
  wireRefresh("#cap-calendar-refresh", calUrl, "calendar", "ics_url", "日程日历");

  wireSwitch("#cap-lyrics-online", "lyrics", "online", "已允许联网查词", "已仅使用本地歌词");
  wirePath("#cap-lyrics-dir", "#cap-lyrics-pick", "#cap-lyrics-clear", "lyrics", "lyrics_dir",
    () => window.neos?.pickFolder?.(), "已设置本地歌词目录", "已清除本地歌词目录");

  wireSwitch("#cap-history-enabled", "media_history", "enabled", "已开启播放历史", "已关闭播放历史");
  const ttlLabels = { 24: "24 小时", 168: "7 天", 720: "30 天", 0: "永久" };
  for (const btn of /** @type {HTMLButtonElement[]} */ ($$("#cap-history-ttl button[data-ttl]"))) {
    btn.onclick = () => {
      const ttl = Number(btn.dataset.ttl);
      const curRaw = S.capabilities.media_history?.config?.ttl_hours;
      if (Number.isInteger(ttl) && ttl >= 0 && (typeof curRaw === "number" ? curRaw : 168) !== ttl) {
        void saveCapability("media_history", { ttl_hours: ttl }, `保留时长已设为${ttlLabels[ttl] || `${ttl} 小时`}`);
      }
    };
  }
  const historyClear = /** @type {HTMLButtonElement | null} */ ($("#cap-history-clear"));
  if (historyClear) historyClear.onclick = async () => { await clearCapability("media_history", "#cap-history-clear", "播放历史"); };

  wireSwitch("#cap-typing-enabled", "typing", "enabled", "已开启打字节奏统计（仅统计频次）", "已关闭打字节奏统计");
}

function selectSettings(group) {
  for (const button of $$("#settings-nav button")) {
    const active = button.dataset.settings === group;
    button.setAttribute("aria-pressed", String(active));
    const target = document.getElementById(button.getAttribute("aria-controls"));
    if (target) target.hidden = !active;
  }
}

function syncHideDockControl() {
  const input = /** @type {HTMLInputElement | null} */ ($("#s-hide-dock"));
  if (!input) return;
  const canHide = !!S.appSettings?.closeToTray;
  input.disabled = !canHide;
  input.checked = canHide && S.appSettings?.hideDockWhenClosed !== false;
  input.title = canHide ? "" : "需先开启「关闭窗口时隐藏到托盘」";
  const desc = $("#s-hide-dock-desc");
  if (desc) {
    desc.textContent = canHide
      ? "仅保留顶部菜单栏图标，重新打开窗口后恢复"
      : "需先开启「关闭窗口时隐藏到托盘」";
  }
}

function renderTransferMode() {
  const status = S.status;
  const dual = status?.device?.dual_hid;
  const hint = $("#s-transfer-desc");
  if (!dual || status?.runner?.state !== "running") {
    hint.textContent = "遇到断连时，可先试串行双通道，再试常规 HID。";
    return;
  }
  const actual = !dual.active ? "常规 HID" : dual.serialized ? "串行双通道" : "并发双通道";
  hint.textContent = "当前使用" + actual + (dual.active && !dual.serialized ? "，遇到断连可试串行双通道。" :
    dual.active ? "，仍有断连可试常规 HID。" : "。");
}

async function openSettings() {
  void refreshMacPermissions();
  const [settings, appSettings] = await Promise.all([api("GET", "/api/settings"), window.neos.appSettings()]);
  S.appSettings = appSettings;
  if (appSettings.theme && appSettings.theme !== S.themePref) applyTheme(appSettings.theme, { persist: false });
  else renderThemeControls();
  $("#s-autostart").disabled = !S.info.autostartSupported;
  $("#s-autostart").title = S.info.autostartSupported ? "" : "安装版支持登录时启动";
  $("#s-autostart").checked = S.info.autostartSupported && !!appSettings.autostart;
  $("#s-tray").checked = !!appSettings.closeToTray;
  syncHideDockControl();
  $("#s-auto-check-updates").checked = appSettings.autoCheckUpdates !== false;
  renderUpdateChannelControls();
  renderUpdateSourceControls();
  $("#s-run").checked = !!settings.run_on_start;
  $("#s-interval").value = settings.interval;
  $("#s-quality").value = settings.quality;
  const transfer = $("#s-transfer");
  transfer.value = settings.transfer_mode || "auto";
  transfer.disabled = !settings.transfer_mode;
  transfer.querySelector('[value="concurrent"]').disabled = window.neos.platform === "darwin";
  renderTransferMode();
  renderDirs(settings.extra_dirs);
  renderUpdateState();
  renderUpdateProgress();
  const sv = S.status ? S.status.service : {};
  $("#s-about").innerHTML = "";
  $("#s-about").append(
    el("div", null, `数据文件夹  ${S.info.dataDir}`),
    el("div", null, `自定义页面  ${S.info.customDir || "design/custom"}`),
    el("div", null, `服务  127.0.0.1:${sv.port ?? "?"} · pid ${sv.pid ?? "?"}${sv.fake ? " · 模拟设备" : ""}`),
    el("div", null, `智能体技能  ${S.info.skillFile || ".claude/skills/neos75-screen/SKILL.md"}`),
    el("div", null, `HTTP API 文档  ${S.info.apiDoc || "sdk/src/neos75screen/service/API.md"}`));
}
function renderDirs(dirs) {
  $("#s-dirs").replaceChildren(...dirs.map((dir, i) => {
    const row = el("div", "dir");
    row.append(el("span", null, dir));
    const del = el("button", "pill ghost round", "×");
    del.onclick = async () => { const s = await act(() => api("PUT", "/api/settings", { extra_dirs: dirs.filter((_, j) => j !== i) })); if (s) { renderDirs(s.extra_dirs); loadWidgets(); } };
    row.append(del);
    return row;
  }));
}
async function saveSetting(changes) {
  const s = await act(() => api("PUT", "/api/settings", changes), "已保存");
  if (s && S.status) S.status.settings = s;
  return s;
}
function renderLog() { $("#log-lines").textContent = S.logs.map(l => `${new Date(l.time * 1000).toLocaleTimeString()}  ${l.message}`).join("\n"); }

// --- shortcut recorder (knob actions, keyboard.js) --------------------------------------------------------
const KEY_NAMES = { ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down", PageUp: "pageup",
  PageDown: "pagedown", Home: "home", End: "end", Insert: "insert", Delete: "delete", Backspace: "backspace",
  Enter: "enter", NumpadEnter: "enter", Tab: "tab", Space: "space", Escape: "esc", PrintScreen: "printscreen",
  CapsLock: "capslock", ContextMenu: "apps", Minus: "-", Equal: "=", Comma: ",", Period: ".", Slash: "/",
  Semicolon: ";", Quote: "'", BracketLeft: "[", BracketRight: "]", Backslash: "\\", Backquote: "`",
  MediaPlayPause: "play_pause", MediaTrackNext: "media_next", MediaTrackPrevious: "media_prev",
  AudioVolumeUp: "volume_up", AudioVolumeDown: "volume_down", AudioVolumeMute: "mute" };

function shortcutFrom(e) {
  const code = e.code;
  let key = null;
  if (/^Key[A-Z]$/.test(code)) key = code.slice(3).toLowerCase();
  else if (/^Digit\d$/.test(code)) key = code.slice(5);
  else if (/^Numpad\d$/.test(code)) key = `num${code.slice(6)}`;
  else if (/^F\d{1,2}$/.test(code)) key = code.toLowerCase();
  else key = KEY_NAMES[code] || null;
  const mods = [e.ctrlKey && "ctrl", e.shiftKey && "shift", e.altKey && "alt",
    e.metaKey && (window.neos?.platform === "darwin" ? "cmd" : "win")].filter(Boolean);
  if (!key) return null;   // only modifiers so far
  return [...mods, key].join("+");
}

// --- screen firmware update & recovery -------------------------------------------------------------------
const FW_STEP_LABELS_PATCH = [
  "准备更新",
  "连接屏幕",
  "连接升级接口并备份原厂固件",
  "校验固件",
  "写入并验证",
  "重启并自动验证",
];
const FW_STEP_LABELS_RESTORE = [
  "准备恢复",
  "连接屏幕",
  "连接升级接口并核验原厂固件",
  "写回原厂固件",
  "重启并生效",
];
const FW_STEP_LABELS_VERIFY = ["检查显示服务", "等待屏幕连接", "核对启动状态", "验证当前页面"];
const FW_STEP_LABELS_BASELINE = ["准备恢复官方基准", "连接屏幕", "核对屏幕资源与固件", "写入并核验官方基准", "确认原版启动"];
const FW_PHASE_TITLES = {
  driver: "正在配置屏幕驱动",
  reconnect: "等待屏幕自动重连",
  boot: "等待屏幕重启",
  trial: "验证屏幕稳定运行",
  display: "等待屏幕确认当前画面",
};
const FW_EMBLEM_SVG = {
  ok: '<svg viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>',
  upgrade: '<svg viewBox="0 0 24 24"><path d="M12 19V5M6 11l6-6 6 6"/></svg>',
  busy: '<svg viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-6.2-8.56"/></svg>',
  usb: '<svg viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2.2"/><rect x="9.5" y="9.5" width="5" height="5" rx="0.8"/><path d="M9 2.5V6M15 2.5V6M9 18v3.5M15 18v3.5M2.5 9H6M2.5 15H6M18 9h3.5M18 15h3.5"/></svg>',
  warn: '<svg viewBox="0 0 24 24"><path d="M12 9v4M12 17h.01"/><path d="M10.3 3.8 1.8 18.4A2 2 0 0 0 3.5 21h17a2 2 0 0 0 1.7-2.6L13.7 3.8a2 2 0 0 0-3.4 0z"/></svg>',
};

function pathBaseName(p) {
  const parts = String(p || "").replace(/[\\/]+$/, "").split(/[\\/]/);
  return parts[parts.length - 1] || String(p || "");
}

function describeRestoreSelection(val, validBackups) {
  if (!val || val === "rescue") return "先检查驱动并等待屏幕启动。只有持续停在升级模式时才核验原厂固件。";
  if (val === "baseline") return "9 月出厂版切换到公开版，11 月内测版保留对应原版。";
  if (val === "auto") {
    if (validBackups.some(b => b.target === "custom_stock")) {
      return "如要恢复你的自定义原厂备份，请在下拉框中直接选中对应备份。";
    }
    return "优先匹配原机备份。没有备份时尝试从屏幕闪存还原。";
  }
  if (val === "unpatch") {
    return "忽略本机备份，直接剥离实时补丁并还原当前基线的官方原厂固件。";
  }
  if (val.startsWith("backup:") || val.startsWith("custom:")) {
    return `已选择：${val.slice(7)}`;
  }
  return "";
}

function updateRestoreHint() {
  const sel = $("#fw-backup-select"), hint = $("#fw-restore-hint");
  if (!sel || !hint) return;
  const validBackups = ((S.fwProbe && S.fwProbe.backups) || []).filter(b => b.valid);
  const text = describeRestoreSelection(sel.value, validBackups);
  if (text) hint.textContent = text;
  const rescue = $("#fw-btn-restore");
  rescue.textContent = !sel.value || sel.value === "rescue" ? "一键救砖"
    : sel.value === "baseline" ? "救砖 · 恢复官方基准" : "救砖 · 恢复原厂";
  rescue.title = text;
}

let firmwareCheckId = 0;
let firmwareChecking = false;
let firmwareRechecked = false;
let firmwareCheckedAt = "";

function firmwareLogLines(logs, result) {
  const summary = result?.summary || result?.message;
  return summary && !logs.includes(summary) ? [...logs, summary] : logs;
}

async function exportFirmwareTrace() {
  const button = $("#fw-btn-export");
  if (button.disabled) return;
  button.disabled = true;
  try {
    const result = await window.neos.exportFirmwareTrace();
    if (!result.canceled) toast(result.ok ? "已导出诊断记录" : result.error || "导出诊断记录失败", !result.ok);
  } catch (e) {
    toast(`导出失败，${errMessage(e)}`, true);
  } finally {
    button.disabled = false;
  }
}

async function refreshFirmwareStatus(reason = "check") {
  if (!window.neos?.firmwareStatus || S.fwJob?.active) return;
  const id = ++firmwareCheckId;
  firmwareChecking = true;
  renderFirmwareView();
  /** @type {FirmwareProbe} */
  const data = await window.neos.firmwareStatus().catch(e => ({ supported: false, error: errMessage(e) }));
  if (id !== firmwareCheckId) return;
  // Read the service's HID state after the separate USB probe. A probe can
  // finish while the screen is changing modes, or after a newer request.
  const status = await api("GET", "/api/status").catch(() => null);
  if (id !== firmwareCheckId) return;
  firmwareChecking = false;
  firmwareRechecked = reason === "recheck";
  if (status) S.status = status;
  else if (data?.supported && !data.fake) data.error ||= "暂时无法读取屏幕状态，请稍后再检查。";
  S.fwProbe = data;
  firmwareCheckedAt = data.supported && !data.error && !data.dfu_error && !data.fake
    ? new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false }) : "";
  if (data?.state && (data.state.active || data.state.lastResult) && !S.fwJob?.active) {
    // A snapshot can describe a previous screen. Restore its log, never its
    // outcome as live state unless handling this job's own completion event.
    S.fwJob = {
      active: !!data.state.active,
      writing: !!data.state.writing,
      mode: data.state.mode || "patch",
      rescue: !!data.state.rescue,
      restoreSource: data.state.restoreSource,
      targetVersion: data.state.targetVersion,
      force: !!data.state.force,
      step: data.state.step || 0,
      total: data.state.total || 6,
      title: data.state.title || "",
      progress: data.state.progress || null,
      lastPhase: reason === "finished" ? S.fwJob?.lastPhase : undefined,
      finishedAt: reason === "finished" ? S.fwJob?.finishedAt : undefined,
      prompt: data.state.prompt || null,
      logs: firmwareLogLines(Array.isArray(data.state.logs) ? [...data.state.logs] : [], data.state.lastResult),
      result: reason === "finished" ? data.state.lastResult : null,
    };
  }
  renderFirmwareView();
  renderStatus();
}

function firmwareUpgradeTitle(upgrade) {
  if (upgrade.reason === "base") return "有新的官方固件可用";
  if (upgrade.reason === "flags") return "实时补丁有更新";
  return `实时补丁第 ${upgrade.latestVersion} 版可用`;
}

// Older probes do not have a release catalog. Explicit versions are always
// checked again by the flasher against the device's complete stock image.
const FW_RELEASES = [
  { version: LATEST_FIRMWARE_PATCH_VERSION, flags: LATEST_FIRMWARE_FLAGS, flags2: LATEST_FIRMWARE_FLAGS2 },
  { version: 5, flags: 255, flags2: 0x3f },
  { version: 4, flags: 127, flags2: 0 },
  { version: 3, flags: 127, flags2: 0, builds: ["V1.0.3 Sep 6 2026 23:18:16", "V1.0.3 Sep 6 2026 20:47:09"] },
];

function firmwareRelease(version) {
  return (S.fwProbe?.release_catalog ?? FW_RELEASES).find(item => item.version === version);
}

function firmwareBuild(value) {
  return String(value || "").trim().replace(/\s+/g, " ");
}

function firmwareFits(release, build) {
  return !!release && (!build || !release.builds || release.builds.some(name => firmwareBuild(name) === build));
}

function firmwareFeaturesMatch(release, details) {
  return !!release && details?.patch_version === release.version
    && details.flags === release.flags && details.flags2 === release.flags2;
}

const FW_BASELINE_LABELS = new Map([
  ["cloud_20260906_2047", "9 月官方公开版"],
  ["beta_20261111_0021", "11 月内测原版"],
]);

// The main process also pins the accepted App hashes independently of the probe.
function firmwareBaselineLabel(details) {
  if (details?.restore_source !== "baseline") return "";
  const target = S.fwProbe?.baseline_targets?.find(item => item.name === details.target);
  if (!target || !target.build_string || firmwareBuild(target.build_string) !== firmwareBuild(details.build_string)
      || !target.stock_shas?.includes(details.stock_sha256)) return "";
  return FW_BASELINE_LABELS.get(details.target) || "";
}

function firmwareWriteMatches(job) {
  const det = job.prompt?.details;
  if (job.targetChanged) return false;
  if (job.restoreSource === "baseline") return job.mode === "restore" && det?.mode === "restore" && !!firmwareBaselineLabel(det);
  if (det?.restore_source === "baseline") return false;
  if (job.mode === "restore") return det?.mode === "restore";
  if (job.mode !== "patch" || det?.mode !== "patch") return false;
  const target = firmwareRelease(job.targetVersion || firmwareTarget(S.fwProbe, S.info).latestVersion);
  if (!firmwareFeaturesMatch(target, det)) return false;
  const build = firmwareBuild(det.build_string);
  return !job.force || (!!build && firmwareFits(target, build)
    && (!job.expectedBuild || build === job.expectedBuild));
}

function firmwareLimitations(version) {
  if (version === 3 || version === 4) return `V${version} 不支持实时调光和双通道 HID。`;
  return version === 5 ? "V5 不支持双通道 HID。" : "";
}

const FW_OUTCOME_TEXT = {
  verified: "画面已验证", unverified: "画面未确认", done: "已完成", already_stock: "已是原厂",
  cancelled: "已取消", awaiting_boot: "等待启动", unknown: "未记录结果", error: "未完成",
};
const FW_CHECKPOINT_TEXT = {
  probe: "已检查升级接口", before: "已读取版本", backup_checked: "已核对备份", image_checked: "已核对固件",
  baseline_ui: "已核对屏幕资源", baseline_selected: "已匹配官方固件", readback_verified: "写入回读一致",
  hello: "已收到启动应答", startup_checked: "启动检查通过", first_frame: "已收到画面确认",
};
const FW_PHASE_LABELS = {
  driver: "驱动",
  download: "下载", extract: "解压", backup: "备份", flash: "写入与回读", boot: "重启",
  trial: "稳定性验证", reconnect: "重连", display: "画面验证",
};

function firmwareSteps(job) {
  if (job.rescue && job.step <= 2) return ["准备检查", "检查驱动与启动状态"];
  return job.mode === "verify" ? FW_STEP_LABELS_VERIFY : job.mode !== "restore" ? FW_STEP_LABELS_PATCH
    : job.baseline || job.restoreSource === "baseline" ? FW_STEP_LABELS_BASELINE : FW_STEP_LABELS_RESTORE;
}

function firmwareVersionLabel(value) {
  const build = firmwareBuild(value);
  const known = {
    "V1.0.3 Sep 6 2026 23:18:16": "出厂版",
    "V1.0.3 Sep 6 2026 20:47:09": "公开版",
    "V1.0.3 Nov 11 2026 00:21:02": "内测版",
  };
  const [, version, month, day, year] = build.match(/^(V[\d.]+) ([A-Za-z]{3}) (\d{1,2}) (\d{4}) /) || [];
  const m = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ").indexOf(month) + 1;
  if (!m) return build;
  return version + " · " + year + "." + String(m).padStart(2, "0") + "." + day.padStart(2, "0")
    + (known[build] ? " " + known[build] : "");
}

function renderFirmwareVersion(node, current, next, detail) {
  if (node.dataset.current === current && node.dataset.next === (next || "") && node.title === detail) return;
  node.dataset.current = current;
  node.dataset.next = next || "";
  node.title = detail;
  node.replaceChildren(el("span", null, current));
  if (next) node.append(el("span", "fw-next", " → " + next));
}

function firmwareActivityText(item) {
  const date = new Date(item.at_ms);
  const two = n => String(n).padStart(2, "0");
  const time = [date.getFullYear(), two(date.getMonth() + 1), two(date.getDate())].join("-") + " "
    + [date.getHours(), date.getMinutes(), date.getSeconds()].map(two).join(":");
  const action = item.rescue ? "一键救砖" : item.mode === "quick" ? "快速验证" : item.mode === "screen" ? "画面传输" : item.mode === "verify" ? "验证显示"
    : item.mode === "restore" ? item.baseline ? "恢复官方基准" : "恢复原厂"
    : item.mode === "patch" ? item.force ? "指定补丁" : "更新补丁" : "固件操作";
  const title = action + (item.version ? " V" + item.version : "") + " · "
    + (item.lost ? "连接断开" : item.mode === "screen" ? "传输异常" : item.code === "DISPLAY_UNVERIFIED" ? "画面未确认"
      : FW_OUTCOME_TEXT[item.outcome] || "未记录结果");
  const issue = ["error", "unknown", "unverified", "awaiting_boot"].includes(item.outcome);
  const stage = item.stage || FW_PHASE_LABELS[item.phase] || firmwareSteps(item)[item.step - 1];
  const info = [time, issue && stage, item.code, item.winerror != null && "WinError " + item.winerror,
    item.disconnectError != null && "断开时 WinError " + item.disconnectError,
    issue && FW_CHECKPOINT_TEXT[item.checkpoint], item.first_ms != null && "画面回执 " + item.first_ms + " ms",
    item.observed_s > 0 && "后台观察 " + item.observed_s + " 秒", item.confirmed != null && "已确认 " + item.confirmed + " 帧",
    item.dual_confirmed != null && "双通道 " + item.dual_confirmed + " 帧"].filter(Boolean).join(" · ");
  // History only contains fields explicitly allowed by firmware-trace. In
  // particular, never attach raw process output, paths or a different device.
  const copy = ["Neos75 Screen " + (S.info?.version || "") + " " + window.neos.platform, title,
    info, item.build, item.dual != null && activeHidLabel({ active: item.dual, serialized: item.serialized })]
    .filter(Boolean).join("\n");
  return { title, info, copy, issue };
}

function firmwareCopyButton(summary) {
  const button = el("button", "pill ghost", "复制摘要");
  button.type = "button";
  button.onclick = async () => {
    try {
      const result = await window.neos.copyText(summary);
      if (result && !result.ok) throw new Error();
      toast("已复制诊断摘要，可直接粘贴反馈");
    } catch {
      toast("复制失败，可改用导出诊断记录", true);
    }
  };
  return button;
}

let historyProbe, historyFilter;
let renderedPrompt, renderedPromptState, renderedResult, renderedResultState;

async function refreshFirmwareActivity() {
  // Reading the local files must not trigger another USB probe or replace a running job.
  const probe = S.fwProbe;
  if (!probe || S.info?.fakeRequested || S.fwJob?.active || !window.neos.firmwareActivity) return;
  const activity = await window.neos.firmwareActivity().catch(() => null);
  if (!activity || S.fwProbe !== probe || S.fwJob?.active) return;
  S.fwProbe = { ...probe, activity };
  renderFirmwareActivity(S.fwProbe);
}

async function showFirmwareIssues() {
  const panel = $("#fw-history-panel");
  $("#fw-errors-only").checked = true;
  renderFirmwareActivity(S.fwProbe);
  if (panel.open) await refreshFirmwareActivity();
  else panel.open = true;
  $("#fw-history").scrollTop = 0;
  panel.scrollIntoView({ block: "nearest" });
  $("#fw-errors-only").focus({ preventScroll: true });
}

function renderFirmwareActivity(probe) {
  const onlyIssues = !!$("#fw-errors-only").checked;
  if (historyProbe === probe && historyFilter === onlyIssues) return;
  historyProbe = probe;
  historyFilter = onlyIssues;
  const rows = (probe?.activity || []).map(firmwareActivityText);
  $("#fw-recent").textContent = rows[0]?.title || "暂无记录";
  const entries = [];
  for (const row of rows) {
    if (onlyIssues && !row.issue) continue;
    const entry = el("div", row.issue ? "fw-activity issue" : "fw-activity");
    const content = el("div");
    content.append(el("strong", null, row.title), el("p", "dim", row.info));
    entry.append(content, firmwareCopyButton(row.copy));
    entries.push(entry);
  }
  if (!entries.length) entries.push(el("p", "fw-empty", onlyIssues ? "暂未记录异常。" : "更新、恢复和显示验证的结果会保存在这台电脑上。"));
  $("#fw-history").replaceChildren(...entries);
}

function firmwareRecovery(code, phase, canVerify) {
  if (code === "DFU_TIMEOUT") return "未能连接升级接口。白屏时请保持供电，静置约 3 分钟后再检查状态。";
  if (code === "RESULT_MISMATCH") return "返回结果与选择的版本不符。请保持连接，重新检查版本后再操作。";
  if (code === "DISPLAY_UNVERIFIED" || phase === "display") return "请保持供电，待连接稳定后用旋钮切到自定义页面，再点「完整验证」确认显示。";
  if (phase === "download") return "请检查网络连接。若屏幕已进入升级模式，请保持供电并先检查状态。";
  if (["flash", "boot", "trial", "reconnect"].includes(phase)) return "请勿拔线或重复写入。保持供电等待屏幕重启，再检查状态。";
  if (phase === "backup") return "请保持连接，检查备份目录的可用空间和写入权限。";
  return canVerify ? "请保持连接，待屏幕稳定后再验证显示。" : "请确认 USB 直连并退出 Aula Hub，然后重新检查状态。";
}

function renderFirmwareSteps(job, step) {
  const list = $("#fw-steps");
  list.classList.toggle("hidden", !job.active);
  if (!job.active) return;
  const diagnosing = job.rescue && step <= 2;
  const names = diagnosing ? ["准备", "检查驱动与启动"] : job.mode === "verify" ? ["检查服务", "连接", "检查启动", "验证画面"]
    : job.mode === "restore" ? ["准备", "连接", "核对固件", "恢复", "重启"]
    : ["准备", "连接", "备份", "校验", "写入", "验证"];
  const current = Math.max(1, step);
  const key = job.mode + ":" + names.length + ":" + current + ":" + job.written;
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  list.replaceChildren(...names.map((name, i) => {
    // An already-installed image may jump straight to verification.
    const writeStep = !diagnosing && job.mode !== "verify" && i === names.length - 2;
    const completed = i + 1 < current && (!writeStep || job.written);
    const node = el("li", i + 1 === current ? "current" : completed ? "past" : "", name);
    if (i + 1 === current) node.setAttribute("aria-current", "step");
    return node;
  }));
}

function renderFirmwareView() {
  const probe = S.fwProbe;
  const st = S.status || {};
  const dev = st.device || {};
  const caps = dev.capabilities || {};
  const sim = !!(st.service?.fake || dev.fake || probe?.fake);
  const job = S.fwJob;
  const running = !!(job && job.active);

  const emblem = $("#fw-emblem"), heroTitle = $("#fw-hero-title"), verPill = $("#fw-ver-pill"), desc = $("#fw-state-desc");
  const btnPatch = $("#fw-btn-patch"), btnRestore = $("#fw-btn-restore"), btnCancel = $("#fw-btn-cancel");
  const whatsNew = $("#fw-whatsnew"), whatsNewLabel = $("#fw-whatsnew-label"), whatsNewList = $("#fw-whatsnew-list");
  const bkPick = $("#fw-backup-pick"), bkSelect = $("#fw-backup-select"), btnPickBk = $("#fw-btn-pick-backup");
  if (!heroTitle) return;

  const validBackups = ((probe && probe.backups) || []).filter(b => b.valid);
  const supported = !!(probe && probe.supported);
  const canBackupFreeRestore = !!(probe && probe.supports_backup_free_restore);
  const fwUp = typeof getFirmwareUpgradeInfo === "function"
    ? getFirmwareUpgradeInfo(st, probe, S.info)
    : null;
  const latestPatchVer = firmwareTarget(probe, S.info).latestVersion;
  const targetVersion = job?.targetVersion || latestPatchVer;
  const verifying = job?.mode === "verify";
  const baseline = job?.mode === "restore" && job.restoreSource === "baseline";
  const phase = job?.progress?.phase;
  const hasPatchVer = Number.isInteger(caps.patch_version) && caps.patch_version > 0;
  const curPatchVer = hasPatchVer ? caps.patch_version : 0;
  const patched = !sim && dev.state === "connected" && dev.realtime === true && hasPatchVer;
  const inDfu = !sim && !!(probe && probe.dfu_present);
  const driverMismatch = !sim && dev.state !== "connected" && (!!probe?.screen_driver_mismatch
    || (!inDfu && dev.error_code === "SCREEN_DRIVER_MISMATCH"));
  const conflict = inDfu && dev.state === "connected";
  const checking = firmwareChecking && !running;
  const unstable = !sim && !inDfu && screenReconnectPaused(st);
  const transferIssue = !sim && !inDfu && (dev.display_trace?.first_error || dev.dual_hid?.error);
  const blocked = checking || conflict || driverMismatch || unstable || !!(probe?.error || probe?.dfu_error);
  const build = !inDfu && dev.state === "connected" ? firmwareBuild(dev.build) : "";
  const currentRelease = firmwareRelease(curPatchVer);
  const official = patched && caps.proto_version === 2 && firmwareFeaturesMatch(currentRelease, caps)
    && firmwareFits(currentRelease, build);
  const waiting = job?.result?.mode === "awaiting_boot" && dev.state !== "connected";
  const result = job?.result;
  const idle = dev.state === "idle" && st.runner?.state === "stopped";
  const baselineLabel = baseline && result?.type === "done" && ["restore", "already_stock"].includes(result.mode)
    && result.baseline_verified === true && result.info?.realtime === false && result.info.model === "ZG06_2.31_V2.0"
    && firmwareBuild(result.info.build) === firmwareBuild(result.build_string) && !job.targetChanged
    ? firmwareBaselineLabel(result) : "";
  const baselineCurrent = baselineLabel && (idle || (dev.state === "connected" && dev.realtime === false
    && build === firmwareBuild(result.info.build) && (!dev.model || dev.model === result.info.model)));
  const checkDisplay = result?.type === "done" && ["patch", "already_latest", "verify"].includes(result.mode);
  const verified = checkDisplay && result.display_verified === true && official && !blocked && !job.targetChanged
    && !!dev.session_id && result.display?.session_id === dev.session_id
    && !dev.display_trace?.first_error && !dev.dual_hid?.error
    && result.info?.patch_version === curPatchVer && (!job.force || job.targetVersion === curPatchVer);
  const unverified = checkDisplay && result.display_verified !== true;
  const idlePatchReady = idle && unverified && !job.targetChanged && ["patch", "already_latest"].includes(result.mode)
    && result.info?.realtime === true && result.info.proto_version === 2
    && firmwareFeaturesMatch(firmwareRelease(result.info.patch_version), result.info);
  const displayFailed = unverified || result?.code === "DISPLAY_UNVERIFIED";
  const quick = official && dev.session_id && dev.verification?.session_id === dev.session_id
    && dev.verification.version === curPatchVer ? dev.verification : null;
  const quickBusy = quick?.state === "waiting" || quick?.state === "observing";
  const quickFailed = quick?.state === "failed";
  const quickReady = official && !!build && !blocked && !inDfu && !transferIssue && !displayFailed
    && !result?.code && result?.mode !== "awaiting_boot" && !quickFailed
    && !!dev.session_id && "verification" in dev && !!dev.display_trace && typeof dev.dual_hid?.active === "boolean"
    && !dev.error && !dev.error_code && st.runner?.state === "running" && !st.runner.error && !st.runner.error_code;
  const isPatchedLatest = patched && !blocked && !fwUp && curPatchVer === latestPatchVer;
  const isPatchUpgradeable = !!fwUp;
  const isStock = !sim && isStockScreenStatus(st);
  const baseUpdate = fwUp?.targetBuild ? fwUp : isStock ? firmwareBaseUpdate(build, probe) : null;
  if (conflict && !running && !checking && !firmwareRechecked && S.view === "firmware") {
    firmwareRechecked = true;
    const id = firmwareCheckId;
    setTimeout(() => {
      if (id === firmwareCheckId && S.view === "firmware") void refreshFirmwareStatus("recheck");
    }, 1000);
  }

  let titleText = "等待屏幕连接";
  let descText = "请用 USB 数据线直连键盘，并退出官方 Aula Hub。";
  let pillText = "";
  let pillCls = "";
  let emblemCls = "";
  let emblemSvg = FW_EMBLEM_SVG.usb;
  let ctaText = "";
  let showCta = false;
  /** @type {string[]} */
  let notes = [];
  let notesHeading = "更新内容";

  if (checking) {
    titleText = "正在检查屏幕状态";
    descText = "请保持连接。";
    emblemCls = "accent busy";
    emblemSvg = FW_EMBLEM_SVG.busy;
  } else if (probe && !supported) {
    titleText = "当前环境暂不支持";
    descText = probe.error || "当前应用缺少内置固件更新组件。";
    emblemCls = "err";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (sim) {
    titleText = "模拟设备模式";
    descText = "当前未连接真实键盘，不会写入任何固件。";
    emblemCls = "warn";
    emblemSvg = FW_EMBLEM_SVG.usb;
  } else if (running) {
    titleText = job.rescue ? "正在救砖" : baseline ? "正在恢复官方基准" : verifying ? "正在验证显示" : job.mode === "restore" ? "正在恢复原机固件"
      : job.force ? `正在安装 V${targetVersion} 正式版` : `正在更新至 V${targetVersion} 实时补丁`;
    if (job.prompt?.kind === "confirm_write") {
      titleText = "等待确认写入";
      descText = "请核对下方的固件版本，确认前不会擦写屏幕。";
    } else if (phase === "driver") descText = "仅为屏幕配置系统驱动，请确认 Windows 管理员授权。";
    else if (job.rescue && job.step <= 2) descText = "请保持供电，正在检查驱动并等待屏幕正常启动。";
    else if (phase === "display") descText = "固件已启动，正在检查当前页面能否稳定显示。";
    else if (phase === "trial") descText = "固件已启动，请保持连接，等待自动验证。";
    else if (phase === "reconnect") descText = "请保持供电，屏幕恢复连接后会自动继续。";
    else if (verifying) descText = "本次不刷写固件，连接稳定后会启动当前页面。";
    else if (job.written) descText = "固件已写入，请保持连接，等待自动验证。";
    else if (job.step === 3) descText = "切换到升级模式时屏幕可能变白，键盘仍能打字，请保持连接。";
    else descText = "请保持 USB 有线连接，期间屏幕会短暂熄灭并自动重启，请勿拔掉数据线。";
    emblemCls = job.prompt ? "accent" : "accent busy";
    emblemSvg = job.prompt ? FW_EMBLEM_SVG.usb : FW_EMBLEM_SVG.busy;
  } else if (driverMismatch) {
    titleText = "请恢复屏幕的 USB 输入设备驱动";
    descText = "点击「一键救砖」恢复屏幕驱动。Windows 会请求管理员授权，无需重刷固件。";
    emblemCls = "err";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (conflict) {
    titleText = "屏幕连接状态不一致";
    descText = "同时检测到正常连接和升级模式，请保持连接，稍后再点「检查更新」。";
    emblemCls = "warn";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (probe?.error || probe?.dfu_error) {
    titleText = "无法确认屏幕状态";
    descText = probe.error || probe.dfu_error;
    emblemCls = "warn";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (job?.rescue && result?.mode === "connected" && result.type === "done" && !inDfu && idle) {
    titleText = "屏幕已恢复通信";
    descText = "本次未写入固件。可启动显示服务，检查当前屏幕。";
    emblemCls = "ok";
    emblemSvg = FW_EMBLEM_SVG.ok;
  } else if (unstable) {
    titleText = "屏幕反复断开，已暂停自动重连";
    descText = "请保持供电，待屏幕稳定后再验证显示。";
    emblemCls = "warn";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (waiting) {
    titleText = "等待屏幕正常启动";
    descText = "已核对固件，本次未重复写入。请保持供电，等待屏幕自动启动。";
    emblemCls = "warn";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (inDfu) {
    const needsDriver = probe.dfu_problem === 28;
    const problem = !!probe.dfu_problem && !needsDriver;
    titleText = "屏幕处于升级模式";
    descText = problem ? "升级接口暂未就绪，请保持供电并检查 Windows 设备管理器。"
      : needsDriver ? "请保持供电。如需使用升级接口，Windows 会提示授权安装 WinUSB。"
      : "请勿反复刷写。保持供电静置约 3 分钟，恢复画面后再连续通电至少 2 分钟。";
    emblemCls = "warn";
    emblemSvg = FW_EMBLEM_SVG.warn;
  } else if (baselineCurrent) {
    titleText = `${baselineLabel}已通过启动验证`;
    descText = (result.mode === "already_stock" ? "本次无需写入。" : "") + "已保留原版，重新打补丁后才能显示自定义页面。";
    emblemCls = "ok";
    emblemSvg = FW_EMBLEM_SVG.ok;
    ctaText = "重新打补丁";
    showCta = true;
  } else if (verified && !quick) {
    titleText = "当前页面已确认显示";
    descText = result.display?.dual_confirmed > 0 ? "双通道 HID 画面已通过持续显示验证。" : "已通过持续显示验证。";
    pillText = `第 ${curPatchVer} 版`;
    pillCls = "ok";
    emblemCls = "ok";
    emblemSvg = FW_EMBLEM_SVG.ok;
  } else if (displayFailed && patched) {
    titleText = "固件已启动";
    descText = "无需重新安装固件，可单独验证当前页面。";
    pillText = `第 ${curPatchVer} 版`;
    emblemSvg = FW_EMBLEM_SVG.usb;
  } else if (patched && curPatchVer > latestPatchVer) {
    titleText = "已安装较新版本";
    descText = `当前固件版本高于应用内置的第 ${latestPatchVer} 版，无需降级。`;
    pillText = `第 ${curPatchVer} 版`;
    pillCls = "ok";
    emblemCls = "ok";
    emblemSvg = FW_EMBLEM_SVG.ok;
  } else if (isPatchedLatest) {
    titleText = "已是最新版本";
    descText = dev.display_trace?.confirmed > 0 ? "固件已启动，屏幕已确认收到画面。" : "固件已启动，尚未确认画面。";
    pillText = `第 ${curPatchVer} 版`;
    if (transferIssue) {
      descText = dev.dual_hid?.error && dev.dual_hid.active === false
        ? "双通道传输出现异常，已切换到常规 HID。可验证显示，无需重刷。"
        : "本次连接出现过传输异常。请保持供电，待屏幕稳定后再验证显示。";
      emblemCls = "warn";
      emblemSvg = FW_EMBLEM_SVG.warn;
    } else if (dev.display_trace?.confirmed > 0) {
      emblemCls = "ok";
      emblemSvg = FW_EMBLEM_SVG.ok;
    }
  } else if (isPatchUpgradeable) {
    const isBaseUpgrade = !!baseUpdate;
    titleText = firmwareUpgradeTitle(fwUp);
    descText = isBaseUpgrade
      ? "将下载并核验官方固件，同时安装实时补丁。写入前会请你确认。"
      : "升级会保留原厂备份，写入前会请你确认。";
    pillText = isBaseUpgrade ? `第 ${curPatchVer} 版 · 可升级基线` : `当前第 ${curPatchVer} 版`;
    pillCls = "accent";
    emblemCls = "accent";
    emblemSvg = FW_EMBLEM_SVG.upgrade;
    ctaText = fwUp.reason === "flags" ? "立即更新" : "立即升级";
    showCta = true;
    notes = isBaseUpgrade
      ? [
        `更新至 ${firmwareVersionLabel(fwUp.targetBuild)}，保留原机备份。`,
        `安装 V${latestPatchVer} 实时补丁，重启后自动验证当前页面。`,
      ]
      : [
        "兼容的设备可使用双通道 HID 加快画面传输",
        "其他设备自动使用常规 HID",
      ];
  } else if (isStock) {
    titleText = "启用实时屏幕";
    descText = baseUpdate ? `将更新官方固件并安装 V${latestPatchVer} 实时补丁，写入前会请你确认。`
      : `安装 V${latestPatchVer} 实时补丁即可显示自定义页面，写入前会请你确认。`;
    pillText = "原厂固件";
    pillCls = "accent";
    emblemCls = "accent";
    emblemSvg = FW_EMBLEM_SVG.upgrade;
    ctaText = "立即启用";
    showCta = true;
    notesHeading = "启用后即可使用";
    notes = [
      "在旋钮循环中新增 Page 7–14，支持实时音乐播放器、磁带、仪表盘与图片视频",
      "兼容的设备可使用双通道 HID 加速",
      "安装前自动备份已核验的原厂固件",
    ];
  } else if (idlePatchReady) {
    titleText = "固件已启动";
    descText = "显示服务已停止，请手动验证当前页面。";
  } else if (idle) {
    titleText = "屏幕显示已停止";
    descText = "启用前会检查屏幕固件，已有合适的补丁时无需写入。";
    ctaText = "启用实时屏幕";
    showCta = true;
  } else if (dev.state === "connected") {
    titleText = "屏幕已连接";
    descText = "暂未读到固件版本，请稍后再点「检查更新」。";
    emblemCls = "ok";
    emblemSvg = FW_EMBLEM_SVG.usb;
  } else if (keyboardConnection() === "wired") {
    titleText = "暂未连接到键盘屏幕";
    descText = "请退出官方 Aula Hub，保持 USB 连接。";
  }

  if (quick && !blocked && !running && !inDfu && !showCta && !displayFailed && !transferIssue) {
    if (quickFailed) {
      titleText = "快速验证未通过";
      descText = quick.code === "FRAME_TIMEOUT" ? "没有收到新画面回执，请将旋钮切到自定义页面，再做完整验证。"
        : "显示连接或传输状态发生变化，请查看异常记录。";
      emblemCls = "warn";
      emblemSvg = FW_EMBLEM_SVG.warn;
    } else if (quickReady && st.runner.visible !== false) {
      if (quick.state === "waiting") {
        titleText = "正在验证当前画面";
        descText = "等待屏幕确认收到新画面。";
        emblemCls = "accent busy";
        emblemSvg = FW_EMBLEM_SVG.busy;
      } else if (quick.state === "observing" || quick.state === "verified") {
        titleText = "当前页面已确认显示";
        descText = quick.state === "observing" ? "正在后台观察 10 秒，你可以继续使用。"
          : "连续 10 秒未发现传输异常或断连。";
        emblemCls = "ok";
        emblemSvg = FW_EMBLEM_SVG.ok;
      }
    }
  }
  if (heroTitle.textContent !== titleText) heroTitle.textContent = titleText;
  if (desc.textContent !== descText) desc.textContent = descText;
  if (emblem) {
    emblem.className = `fw-emblem${emblemCls ? ` ${emblemCls}` : ""}`;
    if (emblem.dataset.icon !== emblemSvg) {
      emblem.dataset.icon = emblemSvg;
      emblem.innerHTML = emblemSvg;
    }
  }
  if (verPill) {
    verPill.textContent = pillText;
    verPill.className = `fw-ver-pill${pillCls ? ` ${pillCls}` : ""}${pillText ? "" : " hidden"}`;
  }
  const hero = $("#fw-hero");
  if (hero) hero.classList.toggle("upgrade-ready", showCta);
  hero.classList.toggle("running", running);
  $("#fw-versions").classList.toggle("hidden", running || (!baselineCurrent && (blocked || inDfu || sim || dev.state !== "connected")));
  $("#fw-btn-issues").classList.toggle("hidden", running || checking || !(unstable || transferIssue || quickFailed));
  $("#fw-checked").textContent = !running && !checking && firmwareCheckedAt ? "上次检查 " + firmwareCheckedAt : "";
  $("#fw-check-label").textContent = checking ? "正在检查…" : "检查更新";
  const visibleBuild = !sim && !blocked ? build : "";
  const currentBase = visibleBuild || (baselineCurrent ? firmwareBuild(result.info.build) : "");
  const patchLabel = !blocked && !inDfu && patched ? "V" + curPatchVer
    : (isStock && !blocked && !inDfu) || baselineCurrent ? "未安装" : "待读取";
  const nextPatch = showCta && (isStock || baselineCurrent || fwUp?.reason === "version") ? "V" + latestPatchVer : "";
  const nextBuild = showCta && baseUpdate?.targetBuild || "";
  const officialLabel = firmwareVersionLabel(currentBase);
  const nextLabel = firmwareVersionLabel(nextBuild);
  renderFirmwareVersion($("#fw-official"), officialLabel || "待读取",
    nextBuild && (nextLabel === officialLabel ? nextBuild : nextLabel), [currentBase, nextBuild].filter(Boolean).join(" → "));
  renderFirmwareVersion($("#fw-patch"), patchLabel, nextPatch, fwUp?.reason === "flags" ? "更新当前补丁功能" : "");
  $("#fw-channel").textContent = !inDfu && !blocked && patched
    ? (dev.dual_hid ? activeHidLabel(dev.dual_hid) : caps.dual_hid ? "待确认" : "常规 HID")
    : patchLabel === "未安装" ? "原厂页面" : "待读取";
  $("#fw-backup-count").textContent = validBackups.length ? validBackups.length + " 份可用备份" : "查看设备详情";
  renderFirmwareActivity(probe);

  $("#fw-btn-refresh").disabled = checking || running;
  btnRestore.classList.toggle("hidden", running || sim);
  btnRestore.classList.toggle("primary", driverMismatch || inDfu || unstable);
  $("#fw-btn-driver-help").classList.toggle("hidden", running || checking || !driverMismatch);
  const canVerify = supported && !checking && !running && !sim && !conflict && !baselineCurrent && !driverMismatch
    && (inDfu || unstable || (idle ? idlePatchReady : !isStock && (!patched || official)));
  const verifyButton = $("#fw-btn-verify"), hint = $("#fw-verify-hint");
  const switchPage = quickReady && st.runner.visible === false;
  verifyButton.dataset.quickSession = canVerify && quickReady ? dev.session_id : "";
  verifyButton.disabled = !canVerify || quickBusy || switchPage;
  verifyButton.textContent = quickBusy ? (quick.state === "observing" ? "后台观察中" : "正在验证…")
    : quickReady ? "快速验证" : "完整验证";
  $("#fw-full-row").classList.toggle("hidden", !canVerify || !quickReady);
  $("#fw-btn-full").disabled = !canVerify || !quickReady || quickBusy;
  verifyButton.classList.toggle("hidden", !canVerify);
  verifyButton.classList.toggle("primary", !showCta);
  if (switchPage && !quickBusy) hint.textContent = "请先用旋钮切到自定义页面。";
  else if (quickReady || quickBusy) {
    // On older releases the upgrade keeps the headline. Show the result next to the button instead.
    if (quick?.state === "observing") hint.textContent = showCta ? "画面已确认，后台观察 10 秒，可继续使用。" : "";
    else if (quick?.state === "verified" && showCta) hint.textContent = "稳定性验证已通过。";
    else hint.textContent = (showCta ? "快速验证" : "") + "约需 1–3 秒，不中断显示。";
  } else if (inDfu || dev.state !== "connected") {
    hint.textContent = "重连后将启动当前页面并完整验证，不刷写固件。";
  } else {
    const channel = dev.dual_hid?.active ? "保留" + activeHidLabel(dev.dual_hid) : "使用常规 HID";
    hint.textContent = `完整验证约需 90 秒，暂停显示并${channel}，不刷写固件。`;
  }
  hint.classList.toggle("hidden", !canVerify || !hint.textContent);
  verifyButton.title = hint.textContent;
  btnPatch.textContent = ctaText || "立即升级";
  btnPatch.classList.toggle("hidden", !showCta || running);
  btnPatch.disabled = !showCta || !supported || sim || running;

  const canContinue = inDfu && !blocked && !waiting && (probe.dfu_problem == null || probe.dfu_problem === 28);
  $("#fw-maint-preview").textContent = canContinue ? "可继续未完成的安装" : "补丁版本与救砖方式";
  $("#fw-continue-row").classList.toggle("hidden", !canContinue);
  $("#fw-btn-continue").disabled = !supported || running || !canContinue;
  const versionSelect = $("#fw-version"), versionButton = $("#fw-btn-version");
  if (!versionSelect.children.length) {
    for (const { version } of FW_RELEASES) {
      const option = el("option", null, `V${version}`);
      option.value = String(version);
      versionSelect.append(option);
    }
    versionSelect.value = String(LATEST_FIRMWARE_PATCH_VERSION);
  }
  if (running && job.force) versionSelect.value = String(targetVersion);
  for (const option of versionSelect.children) {
    option.disabled = !firmwareFits(firmwareRelease(Number(option.value)), build);
  }
  versionSelect.disabled = running || checking;
  const selected = Number(versionSelect.value);
  const compatible = firmwareFits(firmwareRelease(selected), build);
  versionButton.disabled = !supported || sim || running || checking || conflict || driverMismatch || waiting || !compatible
    || !!(probe?.error || probe?.dfu_error) || (inDfu && !canContinue);
  versionButton.textContent = `强制刷入 V${selected}`;
  const noV3 = !!build && !firmwareFits(firmwareRelease(3), build);
  const v3Hint = noV3 ? "此原厂版本不支持 V3。" : selected === 3 ? "V3 仅支持出厂版和 9 月公开版。" : "";
  $("#fw-version-desc").textContent = !compatible ? `当前原厂版本不支持 V${selected}，请选择其他版本。`
    : "保留当前原厂版本。" + v3Hint + firmwareLimitations(selected);
  btnCancel.classList.toggle("hidden", !running || !!job?.prompt || !!job?.writing);
  btnCancel.disabled = !!(job && job.writing && !job.prompt);
  btnCancel.title = btnCancel.disabled ? "正在写入、重启或自动验证，请勿中断" : "";

  if (whatsNew && whatsNewList) {
    const showNotes = notes.length > 0 && !running;
    whatsNew.classList.toggle("hidden", !showNotes);
    if (showNotes) {
      if (whatsNewLabel) whatsNewLabel.textContent = notesHeading;
      whatsNewList.replaceChildren(...notes.map(line => el("li", null, line)));
    }
  }

  const hasBaseline = probe?.supports_baseline_restore === true && probe.baseline_targets?.some(item => FW_BASELINE_LABELS.has(item.name));
  btnRestore.disabled = !supported || sim || running || checking || conflict || !!(probe?.error || probe?.dfu_error)
    || (inDfu && probe.dfu_problem != null && probe.dfu_problem !== 28 && probe.dfu_problem !== 0);
  const showRestorePicker = supported && !sim && !driverMismatch && !conflict && !unstable && !waiting
    && (validBackups.length > 0 || !!S.fwCustomBackupDir || canBackupFreeRestore || hasBaseline);
  if (showRestorePicker && bkPick && bkSelect) {
    const prev = bkSelect.value;
    const opts = [];
    const addOpt = (val, text) => { const op = el("option", null, text); op.value = val; opts.push(op); };
    addOpt("rescue", "自动诊断（推荐）");
    if (canBackupFreeRestore || validBackups.length) addOpt("auto", "恢复原厂 · 自动匹配备份");
    if (hasBaseline) addOpt("baseline", "恢复官方基准");
    for (const b of validBackups) {
      const label = b.target === "custom_stock" ? `自定义原厂 · ${b.build_string || b.target}` : (b.build_string || b.target);
      addOpt(`backup:${b.path}`, `本机备份：${b.name}（${label}）`);
    }
    if (S.fwCustomBackupDir && !validBackups.some(b => b.path === S.fwCustomBackupDir)) {
      addOpt(`custom:${S.fwCustomBackupDir}`, `自定义目录：${pathBaseName(S.fwCustomBackupDir)}`);
    }
    if (canBackupFreeRestore) {
      addOpt("unpatch", "直接从键盘闪存还原官方原厂");
    }
    if (bkSelect.children.length !== opts.length || opts.some((opt, index) =>
      bkSelect.children[index].value !== opt.value || bkSelect.children[index].textContent !== opt.textContent)) {
      bkSelect.replaceChildren(...opts);
      bkSelect.value = prev && opts.some(o => o.value === prev) ? prev : "rescue";
    }
    bkPick.classList.remove("hidden");
    bkSelect.disabled = running;
    if (btnPickBk) btnPickBk.disabled = running;
  } else if (bkPick) {
    if (!running && bkSelect) bkSelect.value = "rescue";
    bkPick.classList.add("hidden");
  }
  updateRestoreHint();

  // Active / last job status (integrated cleanly inside the hero card)
  const jobPanel = $("#fw-job");
  if (!job) {
    jobPanel.classList.add("hidden");
    $("#fw-log-details").classList.add("hidden");
  } else {
    const stepLabels = firmwareSteps(job);
    const totalSteps = stepLabels.length;
    const stepIdx = Math.max(0, Math.min(totalSteps, job.step || 0));
    const humanTitle = FW_PHASE_TITLES[phase] || stepLabels[stepIdx - 1] || job.title || "正在准备…";
    renderFirmwareSteps(job, stepIdx);
    const jobHead = jobPanel.querySelector(".fw-job-head");
    if (jobHead) jobHead.classList.toggle("hidden", !job.active || !!job.prompt);
    $("#fw-job-title").textContent = humanTitle;
    $("#fw-job-step").textContent = stepIdx > 0 ? `第 ${stepIdx} / ${totalSteps} 步` : "";

    const pWrap = $("#fw-progress");
    if (job.active && !job.prompt) {
      pWrap.classList.remove("hidden");
      // The backend reports independent timers and byte counts, not a total.
      const measured = Number.isFinite(job.progress?.percent);
      const pct = measured ? Math.round(Math.max(0, Math.min(100, job.progress.percent))) : 0;
      const pBar = $("#fw-progress-bar");
      pBar.classList.toggle("hidden", !measured);
      pBar.setAttribute("aria-valuenow", String(pct));
      $("#fw-progress-fill").style.width = pct + "%";
      $("#fw-progress-text").textContent = job.progress?.detail || (humanTitle === job.title ? "" : job.title);
      $("#fw-progress-pct").textContent = measured ? (FW_PHASE_LABELS[phase] || "当前阶段") + " " + pct + "%" : "";
    } else {
      pWrap.classList.add("hidden");
    }

    const promptBox = $("#fw-prompt");
    const wrongTarget = job.prompt?.kind === "confirm_write" && !firmwareWriteMatches(job);
    const promptState = [wrongTarget, targetVersion].join("/");
    // Status polling must not replace a focused button or collapse an open verification sheet.
    if (!job.prompt || !job.active) {
      renderedPrompt = null;
      promptBox.classList.add("hidden");
    } else if (renderedPrompt !== job.prompt || renderedPromptState !== promptState) {
      renderedPrompt = job.prompt;
      renderedPromptState = promptState;
      promptBox.classList.remove("hidden");
      const pr = job.prompt, det = pr.details || {};
      const children = [];
      if (wrongTarget) {
        children.push(el("h4", null, "写入目标与本次选择不符"), el("p", null, "请取消并重新检查屏幕状态。"));
      } else if (pr.kind === "confirm_write") {
        const isRestore = det.mode === "restore";
        const heading = baseline ? `将恢复到${firmwareBaselineLabel(det)}` : isRestore ? "准备恢复这台设备的原厂固件"
          : `准备写入 V${det.patch_version || targetVersion} 实时补丁`;
        let body = isRestore
          ? "已核验原厂固件完整无误。写入期间屏幕会短暂熄灭并自动重启（约 30 秒），请保持数据线连接。"
          : "原厂固件已安全备份。写入后屏幕会自动重启，请保持连接，等待自动验证。";
        if (baseline) {
          const change = det.target === "cloud_20260906_2047" ? "9 月出厂版会切换到公开版。" : "保留与屏幕资源匹配的内测原版。";
          body = change + "本次移除实时补丁，保留已有备份，不会自动重装补丁。";
        } else if (isRestore && det.device_build_string && det.build_string && det.device_build_string !== det.build_string) {
          body = "将恢复原厂备份并移除实时补丁。屏幕会短暂熄灭并自动重启，请保持连接。";
        } else if (!isRestore && job.force) {
          body = `将强制刷入 V${targetVersion} 正式版，保留当前原厂版本。${firmwareLimitations(targetVersion)}请保持连接，等待自动验证。`;
        } else if (det.source_kind === "official_base_upgrade") {
          body = "已保留原厂备份。将更新官方固件和实时补丁，重启后自动验证，请保持连接。";
        } else if (det.source_kind === "official_cloud_cdn") {
          body = `已备份原厂固件，将基于原厂云端固件升级至第 ${det.patch_version || latestPatchVer} 版实时补丁。`;
        }
        children.push(el("h4", null, heading));
        if (det.build_string) {
          const from = firmwareBuild(det.device_build_string);
          const to = firmwareBuild(det.build_string);
          const sameLabel = firmwareVersionLabel(from) === firmwareVersionLabel(to);
          const change = el("div", "fw-change");
          renderFirmwareVersion(change, "官方固件　" + (sameLabel && from !== to ? from : firmwareVersionLabel(from || to)),
            from && from !== to ? (sameLabel ? to : firmwareVersionLabel(to)) : "", [from, to].filter(Boolean).join(" → "));
          children.push(change);
        }
        children.push(el("p", null, body));
        const tech = el("details", "fw-tech-details");
        tech.append(el("summary", null, "技术与校验详情"));
        const dl = el("dl", "facts wide fw-confirm-facts");
        const addF = (k, v) => dl.append(el("dt", null, k), el("dd", null, v));
        if (det.source_kind === "official_cloud_cdn" || det.source_kind === "official_base_upgrade") {
          if (det.device_build_string) addF(det.source_kind === "official_base_upgrade" ? "当前基线" : "设备原厂", det.device_build_string);
          if (det.build_string) addF("官方基线", det.build_string);
        } else if (isRestore) {
          if (det.device_build_string) addF("当前固件", det.device_build_string);
          if (det.build_string) addF("恢复目标", `${det.target} · ${det.build_string}`);
        } else if (det.build_string) {
          addF("原厂版本", `${det.target} · ${det.build_string}`);
        }
        if (det.restore_source_label) addF("恢复来源", det.restore_source_label);
        if (det.backup_dir) addF("备份位置", det.backup_dir);
        if (det.snapshot_dir) addF("写入前快照", det.snapshot_dir);
        if (det.range) addF("写入范围", `${det.range}（${det.sectors} 扇区）`);
        const fullSha = det.stock_sha256 || det.sha256;
        if (fullSha) addF("校验摘要", fullSha);
        if (det.write_sha256 && det.write_sha256 !== fullSha) addF("切片校验", det.write_sha256);
        tech.append(dl);
        children.push(tech);
      } else {
        children.push(el("h4", null, pr.title || "需要你的确认"), el("p", null, pr.message || ""));
      }
      const actRow = el("div", "fw-prompt-actions");
      const mkBtn = (cls, text, fn) => { const b = el("button", cls, text); b.type = "button"; b.onclick = fn; return b; };
      if (wrongTarget) {
        actRow.append(mkBtn("pill ghost", "取消", () => replyFirmware("cancel")));
      } else if (pr.kind === "aula_hub") {
        actRow.append(
          mkBtn("pill fw-cta", "已退出，继续", () => replyFirmware("continue")),
          mkBtn("pill ghost", "取消", () => replyFirmware("cancel")),
        );
      } else {
        actRow.append(
          mkBtn("pill fw-cta", baseline ? "确认恢复官方基准" : det.mode === "restore" ? "开始恢复"
            : job.force ? `确认强制刷入 V${targetVersion}` : "开始写入",
            () => replyFirmware("confirm")),
          mkBtn("pill ghost", "取消", () => replyFirmware("cancel")),
        );
      }
      children.push(actRow);
      promptBox.replaceChildren(...children);
      if (S.view === "firmware") requestAnimationFrame(() => promptBox.scrollIntoView({ block: "nearest" }));
    }

    const resBox = $("#fw-result");
    const cancelled = job.result?.mode === "cancelled";
    // Only the current device can establish the installed version. Retain
    // completed operations in the log, not as a second device status card.
    const showResult = !job.active && !checking && !sim && (
      (job.result?.type === "error" && !(job.result.code === "DFU_TIMEOUT" && (inDfu || dev.state === "connected")))
      || cancelled || unverified
    );
    jobPanel.classList.toggle("hidden", !job.active && !showResult);
    const resultState = [canVerify, unstable, probe?.platform].join("/");
    if (!showResult) {
      renderedResult = null;
      resBox.classList.add("hidden");
      resBox.replaceChildren();
    } else if (renderedResult !== result || renderedResultState !== resultState) {
      renderedResult = result;
      renderedResultState = resultState;
      resBox.classList.remove("hidden");
      const warn = cancelled || displayFailed;
      resBox.className = `fw-result ${warn ? "warn" : "err"}`;
      resBox.setAttribute("role", warn ? "status" : "alert");
      resBox.setAttribute("aria-live", warn ? "polite" : "assertive");
      const resTitle = cancelled ? "上次操作已取消" : displayFailed
        ? "画面尚未确认" : "上次操作未完成";
      const activity = result.historyId && probe?.activity?.find(item => item.id === result.historyId);
      const lastPhase = displayFailed ? "display" : activity?.phase || job.lastPhase;
      const stoppedAt = displayFailed ? "" : FW_PHASE_LABELS[lastPhase] || stepLabels[stepIdx - 1];
      const parts = [el("div", "fw-result-title", [resTitle, !cancelled && stoppedAt].filter(Boolean).join(" · "))];
      if (!cancelled) {
        const reason = unverified && result.mode === "patch" ? "固件已写入。" : "";
        const advice = firmwareRecovery(result.code, lastPhase, canVerify);
        parts.push(el("p", null, reason + advice));
      }
      if (result.message || result.summary) {
        const detail = el("details", "fw-tech-details");
        detail.open = !cancelled && !displayFailed && !result.code;
        detail.append(el("summary", null, result.code ? "详细信息 · " + result.code : "详细信息"),
          el("p", null, result.message || result.summary));
        parts.push(detail);
      }
      const btns = el("div", "fw-prompt-actions");
      if (!cancelled) {
        const summary = firmwareActivityText(activity || { mode: job.mode, version: job.targetVersion, baseline, force: job.force,
          at_ms: job.finishedAt || Date.now(), step: stepIdx, phase: lastPhase, code: result.code,
          outcome: displayFailed ? "unverified" : "error" });
        const save = el("button", "pill ghost", "导出诊断记录");
        save.type = "button";
        save.onclick = exportFirmwareTrace;
        btns.append(firmwareCopyButton(summary.copy), save);
      }
      if (job.result.code === "DFU_TIMEOUT" && probe?.platform === "win32") {
        const help = el("button", "pill ghost", "查看白屏排查方法");
        help.type = "button";
        help.onclick = () => openFaq("zadig");
        btns.append(help);
      }
      if (job.result.backup_dir) {
        const openBk = el("button", "pill ghost", "查看原厂备份");
        openBk.type = "button";
        openBk.onclick = () => window.neos.openPath(job.result.backup_dir);
        btns.append(openBk);
      }
      if (btns.children.length) parts.push(btns);
      resBox.replaceChildren(...parts);
    }

    const logDetails = $("#fw-log-details");
    const lines = firmwareLogLines(job.logs, job.result);
    if (logDetails) {
      logDetails.classList.toggle("hidden", !lines.length);
      const label = logDetails.querySelector("summary");
      if (label) label.textContent = running ? "查看运行日志" : "查看上次操作日志";
    }
    const log = lines.join("\n") || "（暂无日志）";
    if ($("#fw-log").textContent !== log) $("#fw-log").textContent = log;
  }

  // Secondary details disclosure: build info, environment, local backups, targets
  const envFacts = $("#fw-env-facts");
  if (envFacts) {
    envFacts.replaceChildren();
    const addE = (k, v) => envFacts.append(el("dt", null, k), el("dd", null, v));
    if (dev.build && dev.state === "connected" && !blocked && !running) addE("当前构建", dev.build);
    if (patched && !blocked && !running) {
      const feats = [];
      if (caps.dual_hid && dev.dual_hid) feats.push(activeHidLabel(dev.dual_hid));
      if (caps.direct_fb) feats.push("直驱双缓冲");
      if (caps.live_backlight) feats.push("实时调光");
      if (caps.button_events) feats.push("按键直通");
      addE("实时补丁", `第 ${curPatchVer} 版 · 协议 ${caps.proto_version ?? 2}${feats.length ? ` · ${feats.join(" / ")}` : ""}`);
    }
    const liveTrace = dev.state === "connected" && !inDfu ? dev.display_trace : null;
    const trace = liveTrace || dev.last_display_trace;
    if (trace) {
      const info = [`已确认 ${trace.confirmed ?? 0} 帧`, `双通道 ${trace.dual_confirmed ?? 0} 帧`];
      if (trace.first_ms != null) info.push(`首帧 ${Math.round(trace.first_ms)} ms`);
      addE(liveTrace ? "本次显示" : "上次显示", info.join(" · "));
      if (trace.seq) addE("最近一帧", [`序号 ${trace.seq}`, trace.stage, trace.channel, `${trace.bytes} 字节`].filter(Boolean).join(" · "));
      const err = trace.first_error;
      if (err) addE("首次错误", [err.stage, err.kind, err.winerror != null ? `WinError ${err.winerror}` : "", `序号 ${err.seq}`].filter(Boolean).join(" · "));
    }
    addE("更新引擎", probe && probe.prebuilt_ready
      ? "内置离线引擎（免下载编译工具链）"
      : (probe && probe.toolchain_ready ? "本地 Arm GNU 工具链已就绪" : "按需准备工具链"));
    addE("刷写驱动", probe && probe.platform === "darwin"
      ? "macOS 原生免驱"
      : "Windows 系统驱动 · 按需安装");
    addE("备份目录", (probe && probe.default_backup_dir) || "~/Tools/aula_neos75_backup");
    if (probe && probe.aula_hub_running) addE("提醒", "检测到 Aula Hub 正在运行，更新前请先退出");
  }
  const bkList = $("#fw-backups");
  if (bkList) {
    const items = (probe && probe.backups) || [];
    if (!items.length) {
      bkList.replaceChildren(el("p", "dim", "首次更新时会自动保存本机原厂备份。"));
    } else {
      bkList.replaceChildren(...items.map(b => {
        const row = el("div", "fw-bk-row");
        const left = el("div");
        left.append(
          el("div", null, `${b.name} ${b.valid ? "· 有效" : "· 未通过校验"}`),
          el("div", "dim", b.valid ? `${b.build_string || b.target}${b.saved_at ? ` · ${b.saved_at}` : ""}` : (b.error || "文件不完整"))
        );
        const btn = el("button", "pill ghost", "打开目录");
        btn.type = "button";
        btn.onclick = () => window.neos.openPath(b.path);
        row.append(left, btn);
        return row;
      }));
    }
  }

  const tgtList = $("#fw-targets");
  if (tgtList) {
    const targets = (probe && probe.supported_targets) || [];
    tgtList.replaceChildren(...targets.map(t => {
      const row = el("div", "fw-tgt-row");
      const title = t.label || (t.name === "factory_20260906_2318" ? "出厂预装版" : t.name);
      row.append(
        el("div", null, `${title} · ${t.build_string}`),
        el("span", `chip ${t.hw_verified ? "ok" : ""}`, t.hw_verified ? "真机验证" : "校验通过")
      );
      return row;
    }));
  }
}

async function startFirmware(mode, extra = {}) {
  if (!window.neos || !window.neos.firmwareStart) return;
  const verifying = mode === "verify";
  const recovery = mode === "restore" ? $("#fw-backup-select").value || "rescue" : "";
  const baseline = recovery === "baseline";
  const rescue = recovery === "rescue";
  if (mode === "restore" && !rescue && (S.fwProbe?.screen_driver_mismatch || S.status?.device?.error_code === "SCREEN_DRIVER_MISMATCH")) return;
  if (extra.restoreSource !== undefined && (!baseline || mode !== "restore" || extra.backupDir !== undefined)) return;
  const version = extra.targetVersion;
  const force = version !== undefined;
  if (force && (mode !== "patch" || version !== Number($("#fw-version").value)
      || !FW_RELEASES.some(item => item.version === version))) return;
  if (!force && extra.force) return;
  const button = $(verifying ? (extra.full ? "#fw-btn-full" : "#fw-btn-verify") : mode === "restore" ? "#fw-btn-restore"
    : force ? "#fw-btn-version" : extra.continueDfu ? "#fw-btn-continue" : "#fw-btn-patch");
  if (button.disabled) return;
  if (verifying && button.dataset.quickSession) {
    // Never silently escalate a stale click to a job that pauses the display.
    button.disabled = true;
    try {
      await api("POST", "/api/screen/verify", { session_id: button.dataset.quickSession });
    } catch (err) {
      toast(errMessage(err), true);
    }
    await reloadStatus();
    renderFirmwareView();
    return;
  }
  const expectDfu = !verifying && !!S.fwProbe?.dfu_present;
  const previousDevice = S.status?.device;
  const expectedBuild = !expectDfu && previousDevice?.state === "connected" ? firmwareBuild(previousDevice.build) : "";
  if (expectDfu || force || mode === "restore") {
    // DFU can time out without any HID event. Don't turn "continue" into
    // a request to put a newly booted screen back in upgrade mode.
    const selection = $("#fw-backup-select")?.value;
    await refreshFirmwareStatus();
    if (!!S.fwProbe?.dfu_present !== expectDfu || button.disabled || S.view !== "firmware") return;
    const device = S.status?.device;
    const changedDevice = !expectDfu && previousDevice?.state === "connected" && (device?.state !== "connected"
      || previousDevice.session_id !== device.session_id || expectedBuild !== firmwareBuild(device.build));
    if (changedDevice || (force && version !== Number($("#fw-version").value))) {
      toast("屏幕连接或目标版本已变化，请重新确认。", true);
      return;
    }
    if (mode === "restore" && (selection || "rescue") !== ($("#fw-backup-select")?.value || "rescue")) {
      toast("备份列表已变化，请重新选择恢复来源。", true);
      return;
    }
  }
  /** @type {FirmwareStartOptions} */
  const opts = { mode };
  if (force) {
    opts.targetVersion = version;
    opts.force = true;
  }
  if (expectDfu) opts.expectDfu = true;
  if (baseline) {
    opts.restoreSource = "baseline";
  } else if (mode === "restore") {
    const sel = ($("#fw-backup-select") && $("#fw-backup-select").value) || "auto";
    if (rescue) {
      opts.rescue = true;
      opts.restoreSource = "auto";
    } else if (sel === "unpatch") {
      opts.restoreSource = "unpatch";
    } else if (sel.startsWith("backup:") || sel.startsWith("custom:")) {
      opts.restoreSource = "backup";
      opts.backupDir = sel.slice(7);
    } else {
      opts.restoreSource = "auto";
    }
  }
  S.fwJob = {
    active: true, writing: false, mode, targetVersion: mode === "patch" ? version ?? LATEST_FIRMWARE_PATCH_VERSION : undefined,
    force, expectedBuild, rescue, restoreSource: opts.restoreSource, step: 0,
    total: verifying ? FW_STEP_LABELS_VERIFY.length : mode === "restore" ? 5 : 6,
    title: baseline ? "准备恢复官方基准…" : verifying ? "准备验证显示…"
      : mode === "restore" ? "准备恢复原机固件…" : "准备更新屏幕固件…",
    progress: null, prompt: null, logs: [], result: null,
  };
  renderFirmwareView();
  renderFirmwareUpgradeChrome();
  const viewsEl = $("#views");
  if (viewsEl) viewsEl.scrollTop = 0;
  const res = await window.neos.firmwareStart(opts).catch(e => ({ ok: false, error: errMessage(e) }));
  if (!res || !res.ok) {
    S.fwJob.active = false;
    S.fwJob.result = { type: "error", code: "START_FAILED", message: (res && res.error) || "启动失败" };
    renderFirmwareView();
    renderFirmwareUpgradeChrome();
    toast((res && res.error) || "启动失败", true);
  }
}

async function replyFirmware(action) {
  if (!S.fwJob || !S.fwJob.prompt) return;
  const job = S.fwJob, prompt = job.prompt, id = prompt.id;
  if (S.fwJob.prompt.kind === "confirm_write" && action === "confirm") {
    if (!firmwareWriteMatches(S.fwJob)) {
      toast("写入目标与本次选择不符，请取消并重新检查状态。", true);
      return;
    }
    S.fwJob.writing = true;
  }
  S.fwJob.prompt = null;
  renderFirmwareView();
  const res = await window.neos.firmwareReply(id, action).catch(e => ({ ok: false, error: errMessage(e) }));
  if (!res?.ok && S.fwJob === job && job.active && !job.prompt) {
    job.prompt = prompt;
    job.writing = false;
    renderFirmwareView();
    toast(res?.error || "未能提交操作，请重新检查。", true);
  }
}

function handleFirmwareEvent(evt) {
  if (!evt || typeof evt !== "object") return;
  if (!S.fwJob) {
    S.fwJob = { active: true, writing: false, mode: evt.mode || "patch", step: 0, total: evt.total || 6,
                title: "", progress: null, prompt: null, logs: [], result: null };
  }
  const j = S.fwJob;
  switch (evt.type) {
    case "started":
      ++firmwareCheckId;
      firmwareChecking = false;
      // A delayed event must not retarget an already requested operation.
      j.targetChanged = j.active && ((evt.mode && j.mode !== evt.mode)
        || (j.restoreSource !== undefined && j.restoreSource !== evt.restoreSource)
        || (j.targetVersion != null && evt.targetVersion != null && j.targetVersion !== evt.targetVersion)
        || (j.force != null && evt.force != null && j.force !== evt.force));
      j.active = true; j.writing = false; j.mode = evt.mode || j.mode; j.total = evt.total || j.total; j.result = null;
      j.written = false;
      j.targetVersion = evt.targetVersion ?? j.targetVersion;
      j.rescue = evt.rescue ?? j.rescue;
      j.restoreSource = evt.restoreSource ?? j.restoreSource;
      j.force = evt.force ?? j.force;
      break;
    case "step":
      j.step = evt.step || j.step; j.total = evt.total || j.total; j.title = evt.title || j.title; j.progress = null;
      break;
    case "progress":
      if (evt.phase === "driver") j.writing = evt.percent !== 100;
      if (j.mode !== "verify" && !(j.rescue && j.step <= 2) && ["flash", "boot", "trial", "reconnect", "display"].includes(evt.phase)) j.writing = true;
      if (evt.phase === "flash" && evt.percent >= 98) j.written = true;
      j.progress = { phase: evt.phase, percent: evt.percent, detail: evt.detail || "" };
      break;
    case "prompt":
      j.prompt = evt;
      break;
    case "log":
      j.logs.push(evt.text || "");
      if (j.logs.length > 300) j.logs.shift();
      break;
    case "done":
    case "error":
      j.lastPhase = j.progress?.phase;
      j.finishedAt = Date.now();
      j.active = false; j.writing = false; j.prompt = null; j.progress = null; j.result = evt;
      if (j.mode === "restore") $("#fw-backup-select").value = "rescue";
      if (j.rescue && evt.type === "done" && evt.mode === "connected") toast("屏幕已恢复通信，未写入固件。");
      else if (evt.mode === "awaiting_boot") toast("请保持供电，等待屏幕启动。");
      else if (evt.type === "error") toast(j.mode === "verify" ? "显示未验证通过，请查看详情" : "屏幕固件操作未完成，请查看详情", true);
      else if (evt.mode !== "cancelled") toast("正在核对屏幕状态。");
      void refreshFirmwareStatus("finished");
      break;
  }
  renderFirmwareView();
  renderStatus();
}

// --- FAQ & troubleshooting view --------------------------------------------------------------------------
/** @param {ScreenDiagnosis | null} diag */
function renderFaqLiveBanner(diag) {
  const banner = $("#faq-live-banner");
  if (!banner) return;
  if (!diag) {
    banner.className = "faq-live hidden";
    banner.replaceChildren();
    return;
  }
  banner.className = `faq-live ${diag.severity}`;
  const main = el("div", "faq-live-main");
  main.append(el("div", "faq-live-title", `检测到当前状态：${diag.title}`), el("div", "faq-live-sub", diag.shortStatus));
  const acts = el("div", "faq-live-actions");
  const jump = el("button", "pill primary", "定位对应解答");
  jump.type = "button";
  jump.addEventListener("click", () => openFaq(diag.faqId));
  acts.append(jump);
  if (diag.code === "STOCK_FIRMWARE") {
    const fw = el("button", "pill", "去一键刷入 →");
    fw.type = "button";
    fw.addEventListener("click", () => showView("firmware"));
    acts.append(fw);
  }
  banner.replaceChildren(main, acts);
}

function renderFaqView() {
  renderFaqLiveBanner(diagnoseScreenIssue(S.status));
  const cats = $("#faq-cats");
  if (cats) {
    cats.replaceChildren(...FAQ_CATEGORIES.map(c => {
      const b = el("button", `pill${S.faqCat === c.id ? " active" : ""}`, c.label);
      b.type = "button";
      b.setAttribute("aria-pressed", String(S.faqCat === c.id));
      b.addEventListener("click", () => { S.faqCat = c.id; S.faqHighlightId = null; renderFaqView(); });
      return b;
    }));
  }
  const input = /** @type {HTMLInputElement | null} */ ($("#faq-search"));
  if (input && input.value !== S.faqQuery) input.value = S.faqQuery;
  const clearBtn = $("#faq-search-clear");
  if (clearBtn) clearBtn.classList.toggle("hidden", !S.faqQuery.trim());

  const items = filterFaqItems(S.faqQuery, S.faqCat);
  const meta = $("#faq-meta");
  if (meta) {
    const hasFilter = Boolean(S.faqQuery.trim() || S.faqCat !== "all");
    meta.textContent = hasFilter ? `共找到 ${items.length} / ${FAQ_ITEMS.length} 条相关解答` : `共 ${FAQ_ITEMS.length} 个问题`;
  }

  const list = $("#faq-list");
  if (!list) return;
  if (!items.length) {
    const empty = el("div", "faq-empty");
    const reset = el("button", "pill", "清空筛选");
    reset.type = "button";
    reset.addEventListener("click", () => { S.faqQuery = ""; S.faqCat = "all"; renderFaqView(); });
    empty.append(el("div", "dim", `没有找到包含「${S.faqQuery}」的条目，可以换个关键词（如 ZG06、原厂、2.4G、驱动）或复制诊断信息反馈。`), reset);
    list.replaceChildren(empty);
    return;
  }

  const searching = Boolean(S.faqQuery.trim());
  list.replaceChildren(...items.map((item, idx) => {
    const det = /** @type {HTMLDetailsElement} */ (el("details", `faq-item${S.faqHighlightId === item.id ? " highlight" : ""}`));
    det.dataset.faqId = item.id;
    det.open = S.faqHighlightId === item.id || (searching && idx < 4) || (!searching && S.faqOpenIds.has(item.id));
    det.addEventListener("toggle", () => {
      if (det.open) S.faqOpenIds.add(item.id);
      else S.faqOpenIds.delete(item.id);
    });
    const sum = el("summary", "faq-summary");
    sum.append(el("span", "faq-tag", item.tag), el("span", "faq-q", item.question));
    const body = el("div", "faq-body");
    body.append(el("p", "faq-lead", item.lead));
    if (item.points && item.points.length) {
      const ul = el("ul", "faq-points");
      for (const pt of item.points) ul.append(el("li", null, pt));
      body.append(ul);
    }
    if (item.actions && item.actions.length) {
      const acts = el("div", "faq-actions");
      for (const actCfg of item.actions) {
        const b = el("button", "pill", actCfg.label);
        b.type = "button";
        b.addEventListener("click", () => {
          if (actCfg.action === "copy_diag") copyDiagnosticReport();
          else if (actCfg.view) {
            showView(actCfg.view);
            if (item.id === "macos" && actCfg.view === "settings" && window.neos.platform === "darwin") selectSettings("permissions");
          }
        });
        acts.append(b);
      }
      body.append(acts);
    }
    det.append(sum, body);
    return det;
  }));
}

/** @param {string | null} [faqId] */
function openFaq(faqId = null) {
  if (faqId) {
    S.faqQuery = "";
    S.faqCat = "all";
    S.faqOpenIds.add(faqId);
    S.faqHighlightId = faqId;
  }
  showView("faq");
  if (faqId) {
    const target = /** @type {HTMLDetailsElement | null} */ (document.querySelector(`details.faq-item[data-faq-id="${faqId}"]`));
    if (target) {
      target.open = true;
      target.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "nearest" });
      const sum = /** @type {HTMLElement | null} */ (target.querySelector("summary"));
      if (sum) sum.focus();
    }
  }
}

// --- views ---------------------------------------------------------------------------------------------------
const VIEWS = ["keys", "knobs", "macros", "advanced", "lighting", "performance", "screen", "plugins", "firmware", "device", "settings", "faq", "log"];
function showView(name) {
  if (!VIEWS.includes(name)) name = "keys";
  S.view = name;
  if (macProviderTimer) { clearInterval(macProviderTimer); macProviderTimer = null; }
  if (macGrantPollTimer) { clearInterval(macGrantPollTimer); macGrantPollTimer = null; }
  if (name === "settings" && window.neos?.platform === "darwin")
    macProviderTimer = setInterval(refreshMacProviders, 5000);
  localStorage.setItem("view", name);
  $$(".nav-item").forEach(b => {
    const active = b.dataset.view === name;
    b.classList.toggle("active", active);
    if (active) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  $$(".view").forEach(v => v.classList.toggle("active", v.dataset.view === name));
  const navFoot = $(".nav-foot");
  if (navFoot) navFoot.classList.toggle("hidden", name === "screen" || name === "keys");
  $("#views").scrollTop = 0;
  if (name !== "screen") { $("#screen-add-menu").hidePopover(); closeDrawer(); standbyPanel.close(); }
  let pending;
  if (KB_VIEWS[name]) pending = showKbView(name);
  else stopRecording();
  if (name === "screen") { ensureScreenBindingData(); renderScreenActions(); renderScreenBrightness(); syncScreenDiagPolling(); }
  else { syncScreenDiagPolling(); }
  if (typeof pageServices !== "undefined") pageServices.pluginsView(name === "plugins");
  if (name === "firmware") pending = refreshFirmwareStatus().catch(e => toast(e.message, true));
  if (name === "settings") pending = openSettings().catch(e => toast(e.message, true));
  if (name === "faq") renderFaqView();
  if (name === "log") api("GET", "/api/log").then(l => { S.logs = l; renderLog(); }).catch(() => renderLog());
  renderFirmwareUpgradeChrome();
  return pending;
}

// --- events ----------------------------------------------------------------------------------------------
function connectEvents() {
  const es = new EventSource(url("/api/events"));
  S.events = es;
  es.onmessage = msg => {
    const e = JSON.parse(msg.data);
    if (typeof pageServices !== "undefined") pageServices.event(e);
    const s = S.status;
    switch (e.type) {
      case "status":
        S.status = e;
        renderMacPermissions();
        S.pages = e.pages;
        renderCycle(); renderLibrary(); renderStatus();
        break;
      case "display_verification":
        void reloadStatus();
        if (e.state === "failed" || e.state === "verified") {
          void refreshFirmwareActivity();
          if (e.state === "failed" && !S.fwJob?.active) toast("快速验证未通过，请查看固件页的异常记录。", true);
        }
        break;
      case "display_trace":
        if (s?.device?.session_id === e.session_id) void reloadStatus();
        if (e.event === "transfer_error") void refreshFirmwareActivity();
        break;
      case "runner": case "device": case "settings":
        reloadStatus();
        break;
      case "capability":
        if (e.name && e.capability && typeof e.capability === "object") {
          S.capabilities[e.name] = e.capability;
          renderCapabilities();
        } else if (S.view === "plugins") {
          void loadCapabilities();
        }
        break;
      case "keyboard":
        if (s) { s.keyboard = e; renderStatus(); }
        break;
      case "tick":
        if (s) {
          Object.assign(s.runner, { fps: e.fps, frames: e.frames, page_index: e.page_index, visible: e.visible });
          if (e.page_index != null && S.pages[e.page_index]) { s.runner.label = S.pages[e.page_index].label; s.runner.page = S.pages[e.page_index].entry; }
          renderStatus();
          if (s.runner.state === "running" && e.frames) refreshMirror(e.frame_version);
        }
        break;
      case "frame":
        if (s && s.runner.state === "running") refreshMirror(e.frame_version);
        break;
      case "page":
        if (s) { s.runner.page_index = e.index; s.runner.label = e.label; renderStatus(); }
        break;
      case "visibility":
        if (s) { s.runner.visible = e.visible; renderStatus(); }
        break;
      case "knob": {
        if (e.knob !== "volume") showKnobStep($("#knob-sim .dial"), e.direction);
        const f = $("#knob-flash");
        f.textContent = { 1: "顺时针 ›", "-1": "‹ 逆时针", 0: "按下" }[e.direction] || "";
        f.style.opacity = 1;
        clearTimeout(f.timer);
        f.timer = setTimeout(() => (f.style.opacity = 0), 900);
        break;
      }
      case "button": {
        const f = $("#knob-flash");
        if (f) {
          const actLabel = e.action === "hold" ? "长按" : "短按";
          f.textContent = `按键 · ${actLabel}`;
          f.style.opacity = 1;
          clearTimeout(f.timer);
          f.timer = setTimeout(() => (f.style.opacity = 0), 900);
        }
        break;
      }
      case "standby":
        if (s) {
          s.runner.standby = e;
          S.frameVersion = S.frameWanted = null;
          S.mirrorSrc = "";
          for (const node of $$("#mirror-img, #nav-mirror, #kb-lcd-img")) node.removeAttribute("src");
          renderStatus();
        }
        break;
      case "backlight":
        if (s && s.device && typeof e.percent === "number") {
          s.device.backlight = {
            percent: e.percent,
            override: !!e.override,
            stock_percent: e.stock_percent ?? s.device.backlight?.stock_percent ?? (e.override ? undefined : e.percent),
          };
          if (e.percent > 0) S.blLastNonZero = e.percent;
          renderScreenBrightness();
        }
        break;
      case "screen_action": {
        if (e.action) {
          const hit = S.screenActItems.find(it => it.action && it.action.id === e.action);
          if (hit && hit.btn) {
            hit.btn.classList.add("action-pulse");
            clearTimeout(hit.btn._pulseTimer);
            hit.btn._pulseTimer = setTimeout(() => hit.btn.classList.remove("action-pulse"), 450);
          }
        }
        break;
      }
      case "knob_action":
        kbFlashGesture(e);
        break;
      case "knobs":
        kbKnobsChanged();
        break;
      case "selection":
        S.pages = e.pages; renderCycle(); renderLibrary();
        if (s) s.pages = e.pages;
        break;
      case "media_upload":
        renderPage5Progress(e);
        break;
      case "log":
        S.logs.push({ time: e.time, message: e.message });
        if (S.logs.length > 400) S.logs.shift();
        if (S.view === "log") renderLog();
        break;
    }
  };
  es.onerror = () => { if (S.status) { S.status.runner.state = S.status.runner.state; } };
}

async function loadWidgets() {
  S.widgets = await api("GET", "/api/widgets");
  if (S.view === "plugins" && typeof pageServices !== "undefined") pageServices.refreshCatalog();
  renderLibrary();
  // Status can arrive first. Reuse existing thumbnails but refresh names and editors from the catalog.
  if (S.pages.length) renderCycle();
  else {
    renderScreenActions();
    renderScreenOptions();
  }
}

// Use the native popover for outside clicks and Escape. Arrows also work without a mouse.
function wireScreenAdd() {
  const add = $("#screen-add");
  const menu = $("#screen-add-menu");
  const items = $$("#screen-add-menu button");
  const behavior = () => S.info?.shots || matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
  $("#views").addEventListener("scroll", () => {
    if (menu.matches(":popover-open")) menu.hidePopover();
  }, { passive: true });
  add.onkeydown = e => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    menu.showPopover();
    items[e.key === "ArrowUp" ? items.length - 1 : 0].focus();
  };
  menu.onkeydown = e => {
    const i = items.indexOf(e.target);
    const next = { ArrowDown:(i + 1) % items.length, ArrowUp:(i - 1 + items.length) % items.length,
      Home:0, End:items.length - 1 }[e.key];
    if (next == null) return;
    e.preventDefault();
    items[next].focus();
  };
  menu.addEventListener("click", e => {
    if (e.target.closest("button")) menu.hidePopover();
  }, true);
  $("#btn-browse").onclick = () => {
    $("#library-search").focus({ preventScroll: true });
    $("#library-section").scrollIntoView({ block: "start", behavior: behavior() });
  };
  $("#back-to-cycle").onclick = () => {
    $("#cycle-tab").focus({ preventScroll: true });
    $("#views").scrollTo({ top: 0, behavior: behavior() });
  };
  $("#btn-add-media").onclick = () => addMediaQuick();
  if (typeof pageServices !== "undefined") {
    $("#btn-install-plugin").onclick = () => act(pageServices.install);
    $("#btn-import-plugin").onclick = async () => {
      const name = await act(pageServices.install);
      if (name) {
        setLibraryFilter("custom");
        openDrawer({ mode: "add", name });
      }
    };
  }
  $("#btn-add-html").onclick = $("#btn-import-html").onclick = () => importHtmlInteractive();
}

// Move only the selected segment's backing. Measure before the click handler
// changes selection, then use the committed state (some keyboard views rebuild).
function wireSegmentMotion() {
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  const selected = 'button:is(.active, [aria-selected="true"])';
  document.addEventListener("click", event => {
    if (S.info?.shots || reduce.matches || document.documentElement.dataset.uiStyle === "renaissance" ||
        !(event.target instanceof Element)) return;
    const button = event.target.closest(":is(.screen-tabs, .seg, .filters) > button");
    if (!button || button.matches(selected)) return;
    const group = button.parentElement;
    const current = group.querySelector(selected);
    if (!current) return;
    const from = current.getBoundingClientRect();
    const to = button.getBoundingClientRect();
    if (!from.width || !to.width) return;
    // A second click can interrupt the slide. Start at the visible position.
    const transform = getComputedStyle(current, "::before").transform;
    const matrix = new DOMMatrixReadOnly(transform === "none" ? undefined : transform);
    const dx = from.x + from.width / 2 + matrix.e - to.x - to.width / 2;
    const ratio = from.width * matrix.a / to.width;
    const view = group.closest(".kb-view");
    const index = view ? [...view.querySelectorAll(".seg")].indexOf(group) : -1;
    requestAnimationFrame(() => {
      const next = button.isConnected ? button : view?.querySelectorAll(".seg")[index]?.querySelector(selected);
      if (!next?.matches(selected) || reduce.matches) return;
      // Avoid sweeping across unrelated options when the row wraps.
      const sameRow = Math.abs(from.y - to.y) < 1;
      next.animate({
        transform: [sameRow ? `translateX(${dx}px) scaleX(${ratio})` : "scale(.88)", "none"],
        scale: ["1", "1.08 .94", ".99 1.02", "1"]
      }, { duration: 310, easing: "cubic-bezier(.25,0,.25,1)", pseudoElement: "::before" });
    });
  }, true);
}

// --- wiring ----------------------------------------------------------------------------------------------
function wire() {
  wireSegmentMotion();
  $(".style-picker").onchange = async e => {
    const value = e.target.value;
    if (value !== "glass" && value !== "renaissance") return;
    applyUIStyle(value);
    if (S.info?.shots) return;
    try {
      S.appSettings = await window.neos.setAppSettings({ uiStyle: value });
    } catch {
      if (document.documentElement.dataset.uiStyle === value) applyUIStyle(S.appSettings?.uiStyle || "glass");
      toast("界面风格保存失败", true);
    }
  };
  standbyPanel.wire();
  wireScreenAdd();
  $("#btn-run").onclick = () => {
    const active = S.status && ["starting", "running", "waiting"].includes(S.status.runner.state);
    act(() => api("POST", `/api/runner/${active ? "stop" : "start"}`), active ? "已停止，设备已释放" : null).then(reloadStatus);
  };
  $("#btn-restart").onclick = () => act(() => api("POST", "/api/runner/restart")).then(reloadStatus);
  const blSlider = /** @type {HTMLInputElement | null} */ ($("#screen-bl-slider"));
  if (blSlider) {
    const finishDrag = () => {
      if (!S.blDragging) return;
      S.blDragging = false;
      const v = Math.max(0, Math.min(100, Math.round(Number(blSlider.value) || 0)));
      if (v > 0) S.blLastNonZero = v;
      if (S.blTimer) { clearTimeout(S.blTimer); S.blTimer = null; }
      S.blHasQueued = false;
      S.blQueued = null;
      void flushBacklight(v);
    };
    blSlider.addEventListener("pointerdown", () => { S.blDragging = true; });
    blSlider.addEventListener("input", () => {
      S.blDragging = true;
      const v = Math.max(0, Math.min(100, Math.round(Number(blSlider.value) || 0)));
      if (v > 0) S.blLastNonZero = v;
      syncBrightnessSlider(blSlider, v, { override: true });
      scheduleBacklight(v);
    });
    blSlider.addEventListener("change", finishDrag);
    blSlider.addEventListener("pointerup", finishDrag);
  }
  const blOff = $("#screen-bl-off");
  if (blOff) {
    blOff.onclick = () => {
      const cur = Number(blSlider ? blSlider.value : 80);
      const next = cur === 0 ? Math.max(10, S.blLastNonZero || 80) : 0;
      if (blSlider) syncBrightnessSlider(blSlider, next, { override: true });
      void flushBacklight(next);
    };
  }
  const blReset = $("#screen-bl-reset");
  if (blReset) {
    blReset.onclick = () => {
      if (S.blTimer) { clearTimeout(S.blTimer); S.blTimer = null; }
      S.blHasQueued = false;
      S.blQueued = null;
      void flushBacklight(null);
    };
  }
  const screenDetails = /** @type {HTMLDetailsElement | null} */ ($("#screen-details"));
  if (screenDetails) {
    screenDetails.addEventListener("toggle", () => { syncScreenDiagPolling(); });
  }
  $("#btn-agent-prompt").onclick = () => act(() => window.neos.copyAgentPrompt(), "已复制提示词，粘贴给智能体即可");
  for (const b of $$("[data-knob]")) b.onclick = () => act(() => api("POST", "/api/knob", { direction: Number(b.dataset.knob) }));
  $(".stock-page5-btn").onclick = () => openPage5Dialog();
  $("#skip-stock-pages").onchange = async e => {
    savingStockCycle = true;
    e.target.disabled = true;
    try {
      await saveSetting({ skip_stock_pages: e.target.checked });
    } finally {
      savingStockCycle = false;
      renderStockCycle();
    }
  };
  $("#library-search").oninput = renderLibrary;
  $("#filters").onclick = e => {
    const b = e.target.closest("[data-filter]");
    if (!b) return;
    setLibraryFilter(b.dataset.filter);
  };
  $("#screen-options").onsubmit = e => { e.preventDefault(); void commitScreenOptions(S.screenOpt); };
  $("#d-options").onsubmit = e => { e.preventDefault(); $("#d-primary").click(); };
  $("#d-close").onclick = closeDrawer;
  $("#scrim").onclick = closeDrawer;
  $("#d-primary").onclick = drawerPrimary;
  $("#d-save-page5").onclick = () => {
    const d = S.drawer;
    if (!d || !isMediaWidget(d.widget)) return;
    const opts = d.options;
    openPage5Dialog({
      path: opts.src || "",
      fit: opts.fit,
      speed: opts.speed,
      fps: opts.fps,
      zoom: opts.zoom,
      cx: opts.cx,
      cy: opts.cy,
    });
  };
  $("#d-remove").onclick = async () => { if (S.drawer && (await removePage(S.drawer.index))) closeDrawer(); };
  $("#d-file").onclick = () => S.drawer && window.neos.showItem(S.drawer.widget.path);
  wirePage5Dialog();
  // Prevent Electron from navigating when local files are dropped anywhere in the window.
  document.addEventListener("dragover", e => { if (hasExternalFiles(e)) e.preventDefault(); });
  document.addEventListener("drop", e => { if (hasExternalFiles(e)) e.preventDefault(); });
  const cycleEl = $(".cycle-section");
  cycleEl.addEventListener("dragover", e => {
    if (!hasExternalFiles(e)) return;
    e.preventDefault();
    cycleEl.classList.add("file-drop-active");
  });
  cycleEl.addEventListener("dragleave", e => {
    if (!cycleEl.contains(/** @type {Node | null} */ (e.relatedTarget))) cycleEl.classList.remove("file-drop-active");
  });
  cycleEl.addEventListener("drop", e => {
    if (!hasExternalFiles(e)) return;
    e.preventDefault();
    clearDrop();
    handleDroppedFilesOnCycle(extractDroppedPaths(e), S.pages.length);
  });
  const libEl = $("#library-section");
  libEl.addEventListener("dragover", e => {
    if (!hasExternalFiles(e)) return;
    e.preventDefault();
    libEl.classList.add("file-drop-active");
  });
  libEl.addEventListener("dragleave", e => {
    if (!libEl.contains(/** @type {Node | null} */ (e.relatedTarget))) libEl.classList.remove("file-drop-active");
  });
  libEl.addEventListener("drop", async e => {
    if (!hasExternalFiles(e)) return;
    e.preventDefault();
    clearDrop();
    const paths = extractDroppedPaths(e);
    const htmls = paths.filter(p => HTML_PATH_RE.test(p));
    if (htmls.length) {
      for (const h of htmls) await importHtmlInteractive(h);
      return;
    }
    const mediaFiles = paths.filter(p => MEDIA_PATH_RE.test(p));
    if (mediaFiles.length) {
      await handleDroppedFilesOnCycle(mediaFiles, S.pages.length);
      return;
    }
    toast("仅支持拖入图片、动图、视频或 .html 屏幕页面", true);
  });
  $("#nav").onclick = e => { const b = e.target.closest(".nav-item"); if (b) showView(b.dataset.view); };
  $(".nav-foot").onclick = () => showView("screen");
  $("#tb-status").onclick = () => showView("device");
  for (const btn of $$("#settings-nav button")) btn.onclick = () => selectSettings(btn.dataset.settings);
  document.addEventListener("click", e => {
    const target = /** @type {HTMLElement | null} */ (e.target);
    const btn = /** @type {HTMLButtonElement | null} */ (target?.closest?.("button[data-external-url]"));
    if (!btn) return;
    openSafeExternalUrl(btn.dataset.externalUrl);
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && S.frameWanted != null && S.frameWanted !== S.frameVersion) refreshMirror(S.frameWanted);
  });
  document.addEventListener("keydown", e => {
    if (e.key !== "Escape" || e.isComposing || KB.recording || $("dialog[open]")) return;
    if (!$("#drawer").classList.contains("hidden")) { closeDrawer(); return; }
    const cancel = $(".view.active .kb-picker-head .round, .view.active .swap-cancel");
    if (cancel) cancel.click();
  });
  $("#s-autostart").onchange = async e => { S.appSettings = await window.neos.setAppSettings({ autostart: e.target.checked }); toast(S.appSettings.autostart ? "已设为开机启动" : "已取消开机启动"); };
  $("#s-tray").onchange = async e => {
    S.appSettings = await window.neos.setAppSettings({ closeToTray: e.target.checked });
    syncHideDockControl();
  };
  const hideDock = /** @type {HTMLInputElement | null} */ ($("#s-hide-dock"));
  if (hideDock) {
    hideDock.onchange = async e => {
      const target = /** @type {HTMLInputElement} */ (e.target);
      S.appSettings = await window.neos.setAppSettings({ hideDockWhenClosed: target.checked });
      syncHideDockControl();
      toast(S.appSettings.hideDockWhenClosed ? "关闭窗口后将从程序坞隐藏，可从顶部菜单栏重新打开" : "关闭窗口后将保留程序坞图标");
    };
  }
  $("#s-auto-check-updates").onchange = async e => {
    S.appSettings = await window.neos.setAppSettings({ autoCheckUpdates: e.target.checked });
    toast(S.appSettings.autoCheckUpdates ? "已开启自动检查新版本" : "已关闭自动检查新版本（仍可手动检查）");
    if (S.appSettings.autoCheckUpdates && !S.updateInfo) {
      runUpdateCheck({ force: false, quiet: true }).catch(() => {});
    }
  };
  for (const btn of $$("#s-update-channel button[data-channel]")) {
    btn.onclick = async () => {
      if (S.updateProgress && S.updateProgress.active) return;
      const ch = btn.dataset.channel === "beta" ? "beta" : "stable";
      const prev = currentUpdateChannel();
      const wasAuto = !!(S.appSettings && S.appSettings.updateChannelAuto);
      if (ch === prev && !wasAuto) return;
      S.appSettings = await window.neos.setAppSettings({ updateChannel: ch });
      if (ch !== prev) renderUpdateState(null);
      else renderUpdateChannelControls();
      toast(ch === "beta" ? "已切换至测试版通道（Pre-release）" : "已切换至正式版通道");
      runUpdateCheck({ force: true, quiet: false }).catch(() => {});
    };
  }
  for (const btn of $$("#s-update-source button[data-source]")) {
    btn.onclick = async () => {
      if (S.updateProgress && S.updateProgress.active) return;
      const raw = btn.dataset.source;
      const src = raw === "mirror" || raw === "github" ? raw : "auto";
      const prev = currentUpdateSource();
      if (src === prev) return;
      S.appSettings = await window.neos.setAppSettings({ updateSource: src });
      renderUpdateState(null);
      const label = src === "mirror" ? "国内镜像源" : (src === "github" ? "GitHub 官方" : "自动（GitHub 优先，失败自动切镜像）");
      toast(`已切换更新源：${label}`);
      runUpdateCheck({ force: true, quiet: false }).catch(() => {});
    };
  }
  $("#tb-fw-update").onclick = () => jumpToFirmwareUpgrade();
  $("#fw-banner-cta").onclick = () => jumpToFirmwareUpgrade();
  $("#fw-banner-dismiss").onclick = () => {
    const fwUp = typeof getFirmwareUpgradeInfo === "function"
      ? getFirmwareUpgradeInfo(S.status, S.fwProbe, S.info)
      : null;
    S.fwBannerDismissedVer = (fwUp && fwUp.latestVersion) || LATEST_FIRMWARE_PATCH_VERSION;
    renderFirmwareUpgradeChrome();
  };
  $("#tb-update").onclick = () => jumpToUpdateSection();
  $("#s-run").onchange = e => saveSetting({ run_on_start: e.target.checked });
  $("#s-interval").onchange = e => saveSetting({ interval: Number(e.target.value) });
  $("#s-quality").onchange = e => saveSetting({ quality: Number(e.target.value) });
  $("#s-transfer").onchange = async e => {
    const select = e.target;
    const previous = S.status?.settings?.transfer_mode || "auto";
    select.disabled = true;
    try {
      const saved = await saveSetting({ transfer_mode: select.value });
      select.value = saved?.transfer_mode || previous;
      await reloadStatus();
    } finally {
      select.disabled = false;
    }
  };
  wireCapabilities();
  $("#s-mac-refresh").onclick = () => { void refreshMacPermissions({ retryDenied: true }); };
  $("#s-mac-guide").onclick = () => openMacSetupDialog();
  wireMacSetupDialog();
  if (window.neos?.onMacPermissionsUpdated) {
    window.neos.onMacPermissionsUpdated(probe => applyMacProbeUpdate(probe));
  }
  if (window.neos?.platform === "darwin") window.addEventListener("focus", () => {
    if (S.view === "settings") void refreshMacPermissions();
    else void probeMacPermissions();
  });
  $("#s-add-dir").onclick = async () => {
    const dir = await window.neos.pickFolder();
    if (!dir) return;
    const current = (await api("GET", "/api/settings")).extra_dirs;
    const s = await act(() => api("PUT", "/api/settings", { extra_dirs: [...current, dir] }), "已添加文件夹");
    if (s) { renderDirs(s.extra_dirs); loadWidgets(); }
  };
  $("#s-check-update").onclick = () => runUpdateCheck({ force: true, quiet: false });
  $("#s-install-update").onclick = () => runInAppUpdate();
  $("#s-cancel-update").onclick = async () => {
    const res = await window.neos.cancelUpdate();
    if (res && !res.ok && res.error) toast(res.error, true);
  };
  $("#s-download-update").onclick = () => window.neos.openUpdateLink("download");
  $("#s-release-notes").onclick = () => window.neos.openUpdateLink("release");
  if (window.neos.onUpdateStatus) window.neos.onUpdateStatus(info => renderUpdateState(info));
  if (window.neos.onUpdateProgress) window.neos.onUpdateProgress(prog => renderUpdateProgress(prog));
  if (window.neos.onOpenUpdateView) window.neos.onOpenUpdateView(() => jumpToUpdateSection());
  $("#manual-open").onclick = async () => {
    const opened = await window.neos.openManual().catch(() => false);
    if (!opened) toast("无法打开说明书，请检查默认浏览器设置。", true);
  };
  $("#faq-copy-diag").addEventListener("click", () => copyDiagnosticReport());
  $("#faq-goto-log").addEventListener("click", () => showView("log"));
  $("#faq-search").addEventListener("input", e => {
    S.faqQuery = /** @type {HTMLInputElement} */ (e.target).value;
    S.faqHighlightId = null;
    renderFaqView();
  });
  $("#faq-search-clear").addEventListener("click", () => {
    S.faqQuery = "";
    S.faqHighlightId = null;
    renderFaqView();
    /** @type {HTMLElement | null} */ ($("#faq-search"))?.focus();
  });
  $("#btn-copy-diag").addEventListener("click", () => copyDiagnosticReport());
  $("#btn-log-faq").addEventListener("click", () => openFaq(null));
  $("#fw-btn-refresh").onclick = () => refreshFirmwareStatus();
  $("#fw-btn-driver-help").onclick = () => openFaq("screen-driver");
  $("#fw-btn-export").onclick = exportFirmwareTrace;
  $("#fw-errors-only").onchange = () => renderFirmwareActivity(S.fwProbe);
  $("#fw-btn-issues").onclick = showFirmwareIssues;
  $("#fw-history-panel").ontoggle = () => {
    if ($("#fw-history-panel").open) void refreshFirmwareActivity();
  };
  $("#fw-btn-verify").onclick = () => startFirmware("verify");
  $("#fw-btn-full").onclick = () => startFirmware("verify", { full: true });
  $("#fw-btn-patch").onclick = () => startFirmware("patch");
  $("#fw-btn-continue").onclick = () => startFirmware("patch", { continueDfu: true });
  $("#fw-version").onchange = () => renderFirmwareView();
  $("#fw-btn-version").onclick = () => startFirmware("patch", { targetVersion: Number($("#fw-version").value) });
  $("#fw-btn-restore").onclick = () => startFirmware("restore");
  $("#fw-backup-select").onchange = () => { updateRestoreHint(); $("#fw-btn-restore").scrollIntoView({ block: "nearest" }); };
  $("#fw-btn-pick-backup").onclick = async () => {
    const dir = await window.neos.pickFolder();
    if (!dir) return;
    S.fwCustomBackupDir = dir;
    renderFirmwareView();
    const sel = $("#fw-backup-select");
    const validBackups = ((S.fwProbe && S.fwProbe.backups) || []).filter(b => b.valid);
    const matched = validBackups.find(b => b.path === dir);
    if (sel) {
      sel.value = matched ? `backup:${matched.path}` : `custom:${dir}`;
      updateRestoreHint();
    }
  };
  $("#fw-btn-cancel").onclick = async () => {
    const res = await window.neos.firmwareCancel();
    if (res && !res.ok && res.error) toast(res.error, true);
  };
  if (window.neos.onFirmwareEvent) window.neos.onFirmwareEvent(evt => handleFirmwareEvent(evt));
  SYSTEM_LIGHT_MQ.addEventListener("change", () => {
    if (S.themePref === "auto") applyTheme("auto", { persist: false });
    else renderThemeControls();
  });
  window.addEventListener("storage", e => {
    if (e.key === "neos75-theme") applyTheme(e.newValue || "hades", { persist: false });
  });
  window.neos.onServiceExit(() => toast("连接已断开，请重试或重新打开应用", true));
  window.neos.onServiceRestarted(({ service }) => {
    // the app restarted the service transparently: bind the new token/event stream and refresh if needed
    attachService(service);
    if (typeof KB !== "undefined" && KB.view === S.view && !KB.state) showKbView(S.view, true);
  });
}

// --- screenshot hooks (app started with --shots) ---------------------------------------------------------
async function waitForShot(label, check, timeout) {
  const end = performance.now() + timeout;
  while (!check()) {
    if (performance.now() >= end) throw Error("截图等待超时 · " + label);
    await new Promise(resolve => setTimeout(resolve, 30));
  }
}

window.__shots = {
  ready: async name => {
    await waitForShot(name, () => {
      if (S.view === "plugins" && !$("#plugin-list [data-entry]")) return false;
      if ((S.view === "plugins" || S.drawer) && pageServices.pending()) return false;
      if (KB_VIEWS[S.view] && !KB.state) throw Error(KB.error || "键盘未就绪");
      // A drawer reuses one image. Its previous load can still be marked ready.
      if (S.drawer && $("#d-crop-stage").classList.contains("hidden") &&
          $("#d-preview").src !== previewUrl(currentEntry(), S.drawer.label)) return false;
      for (const img of $$("img[data-preview], #d-preview, img.crop-media")) {
        if (!img.offsetParent || !img.getAttribute("src")) continue;
        const rect = img.getBoundingClientRect();
        if (rect.bottom <= 0 || rect.top >= innerHeight || rect.right <= 0 || rect.left >= innerWidth) continue;
        if (!img.complete || (!img.matches(".crop-media") && !img.classList.contains("ready"))) return false;
        if (!img.naturalWidth) throw Error(name + " 预览失败 · " + (img.alt || img.id));
      }
      return true;
    }, 60000);
    await document.fonts.ready;
    // Hidden windows can throttle animation frames. The capture itself forces a repaint.
    await new Promise(resolve => {
      const timer = setTimeout(resolve, 80);
      requestAnimationFrame(() => requestAnimationFrame(() => { clearTimeout(timer); resolve(undefined); }));
    });
  },
  knob: async direction => {
    await waitForShot("模拟屏幕", () => S.widgets.length && S.status?.runner.frames && S.mirrorSrc, 120000);
    const before = S.mirrorSrc, index = S.status.runner.page_index;
    await api("POST", "/api/knob", { direction });
    if (S.pages.length === 1) return;
    await waitForShot("旋钮切页", () => S.status.runner.page_index !== index
      && S.mirrorSrc && S.mirrorSrc !== before, 60000);
  },
  openOptions: () => { showView("screen"); const i = S.pages.findIndex(p => p.name === "neos_photo"); openDrawer({ mode: "edit", index: i < 0 ? 0 : i }); },
  openLibraryItem: name => { showView("screen"); openDrawer({ mode: "add", name }); },
  openPage5: preset => { showView("screen"); openPage5Dialog(preset || {}); },
  view: name => showView(name),
  selectKey: (row, col) => { KB.target = { kind: "key", row, col, code: KB.state.keymap[KB.layer][row][col] }; renderKb(); },
  bindingSearch: query => {
    const input = $(".key-find");
    input.value = query;
    input.dispatchEvent(new Event("input"));
  },
  selectKnob: (knob, gesture, tab) => { KB.target = { kind: "knob", knob, gesture, tab }; renderKb(); },
  demoMacro: () => {
    KB.macroDraft = structuredClone(KB.state.macros);
    KB.macroDraft[0] = [{ type: "down", code: 0xe0 }, { type: "tap", code: 0x06 }, { type: "up", code: 0xe0 },
                        { type: "delay", ms: 80 }, { type: "text", text: "hello" }, { type: "tap", code: 0x28 }];
    renderKb();
  },
  openSettings: () => showView("settings"),
  selectSettings: group => selectSettings(group),
  setTheme: theme => applyTheme(theme, { persist: false }),
  closeAll: () => {
    closeDrawer();
    const dlg = /** @type {HTMLDialogElement | null} */ ($("#page5-dialog"));
    if (dlg && dlg.open) dlg.close("cancel");
    KB.target = KB.tdTarget = KB.macroPick = null;
    KB.layer = 0;
    KB.bindingQuery = "";
  },
  scrollLibrary: () => { showView("screen"); $("#library-section").scrollIntoView(); },
};

(async function main() {
  S.info = await window.neos.info();
  const savedApp = await window.neos.appSettings().catch(() => null);
  applyUIStyle(S.info.shots ? "glass" : savedApp?.uiStyle || document.documentElement.dataset.uiStyle || "glass");
  if (savedApp) {
    S.appSettings = savedApp;
    applyTheme(savedApp.theme || S.themePref, { persist: false });
  } else {
    renderThemeControls();
  }
  applyArt();
  wire();
  if (window.neos?.platform === "darwin") void probeMacPermissions({ maybeOnboard: true });
  if (S.info.updateInfo) renderUpdateState(S.info.updateInfo);
  if (S.info.updateProgress) renderUpdateProgress(S.info.updateProgress);
  if (S.info.justUpdated && S.info.version) toast(`已自动更新至 v${S.info.version}`);
  if (S.info.service) {
    attachService(S.info.service);
    void window.neos.desktopReady();
  } else {
    showView(defaultView());
  }
})();
