// Widget data. Defaults are sample values (overridable with URL parameters for previews); the live runner
// calls window.neos75Update({...}) with real values, which re-renders through window.render().
const Q = new URLSearchParams(location.search);
// The same defaults and aliases are used by the catalog, standalone previews and in-place edits.
const optionSchema = (() => {
  const raw = document.querySelector('meta[name="screen:options"],meta[name="neos75:options"]')?.content;
  if (!raw) return [];
  try {
    const schema = JSON.parse(raw);
    return Array.isArray(schema) ? schema : [];
  } catch { return []; }
})();
function pageOptions(values) {
  const opts = { ...values };
  for (const opt of optionSchema) {
    if (!opt?.aliases || !Object.hasOwn(values, opt.key)) continue;
    const alias = opt.aliases[values[opt.key]];
    if (!alias || typeof alias !== "object" || Array.isArray(alias)) continue;
    for (const [key, value] of Object.entries(alias)) {
      if (key === opt.key || !Object.hasOwn(values, key)) opts[key] = String(value);
    }
  }
  return opts;
}
// Offline artwork for "Aerial Cartography — Coastlines". Resolve beside the script, also for custom pages.
const SAMPLE_ARTWORK = new URL("coastlines.jpg", document.currentScript.src).href;
const _initialArt = Q.get("artwork") === "none" ? "" : (Q.get("artwork") || SAMPLE_ARTWORK);
const DATA = {
  frame: null,  // live page time, knob gestures and page actions, valid for this update only
  time: Q.get("time") || "10:42:18",
  weekday: Q.get("weekday") || "Saturday", day: Q.get("day") || "07", month: Q.get("month") || "November",
  year: Q.get("year") || "2026",
  next: Q.get("next") || "Design review", nextAt: Q.get("nextAt") || "11:30 · in 48 min",
  cpu: +(Q.get("cpu") || 37), gpu: +(Q.get("gpu") || 52), mem: +(Q.get("mem") || 61),
  temp_source: Q.get("temp_source") || "gpu", temp: +(Q.get("temp") || 58), disk: +(Q.get("disk") || 34),
  net: +(Q.get("net") || 12.4), net_up: +(Q.get("net_up") || 3.2),
  title: Q.get("title") || "Aerial Cartography", artist: Q.get("artist") || "Low Tide Orchestra",
  album: Q.get("album") || "Coastlines", pos: +(Q.get("pos") || 134), dur: +(Q.get("dur") || 338),
  playing: true, has_media: true,
  artwork: _initialArt, artwork_id: _initialArt ? "sample-coast" : "",
  artwork_color: Q.get("artwork_color") || (_initialArt ? "#3e77cc" : ""),
  // Live-updatable page query options (`neos75SetOptions` updates this in place without reloading the tab).
  options: pageOptions(Object.fromEntries(Q.entries())),
  // keyboard status bar (neos/status.js); live: Screen.keyboard(), null battery = not reported
  kb_battery: Q.get("kb_battery") === "none" ? null : +(Q.get("kb_battery") || 86),
  kb_charging: Q.get("kb_charging") === "1", kb_link: +(Q.get("kb_link") || 4),
  page_label: Q.get("page") ? `Page ${Q.get("page")}` : "",  // live: from the runner (cycle position)
  lvl_l: +(Q.get("lvl_l") || 0.42), lvl_r: +(Q.get("lvl_r") || 0.31),  // live: real output peak 0..1
  spec: [.78,.82,.8,.74,.7,.62,.58,.6,.55,.5,.56,.6,.52,.5,.54,.57,.52,.48,.42,.4,.33,.3,.25,.18],  // live: 24 bands 0..1
};
const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const mmss = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
// Elapsed live page time. Previews, cache renders and option edits never advance an animation.
function widgetFrameMs(maxMs = Infinity) {
  const frame = DATA.frame;
  if (!frame?.active || !Number.isFinite(frame.dt_ms) || !(maxMs > 0)) return 0;
  return Math.max(0, Math.min(maxMs, frame.dt_ms));
}
function widgetOption(key) {
  const value = DATA.options?.[key];
  if (value != null && value !== "") return String(value);
  return String(optionSchema.find(opt => opt?.key === key)?.default ?? "");
}
function widgetActions(gestures = {}) {
  const actions = [];
  for (const item of DATA.frame?.actions || []) actions.push(typeof item === "string" ? item : item?.action);
  for (const item of DATA.frame?.inputs || []) {
    const action = gestures[item.gesture];
    if (action) actions.push(action);
  }
  return actions;
}
// A foreground stopwatch with a variable rate (pixels, beats, etc. per second).
function widgetTimeline() {
  return {
    running: false, elapsedMs: 0, position: 0,
    reset(start = false) {
      this.running = start;
      this.elapsedMs = this.position = 0;
    },
    advance(rate = 1) {
      if (!this.running) return;
      const ms = widgetFrameMs();
      this.elapsedMs += ms;
      this.position += ms * rate / 1000;
    },
  };
}

// Opt-in page.state@1 binding. Only the declared scalar fields can change in a frame.
let _pageState = null;
function widgetState(defaults) {
  const value = { ...defaults }, keys = Object.keys(defaults);
  _pageState = {
    restore() {
      const row = DATA.feeds?.state;
      if (row?.state !== "ready" && row?.state !== "empty") return;
      const data = row.value?.data;
      for (const key of keys) {
        const v = data?.[key];
        value[key] = typeof v === typeof defaults[key] ? v : defaults[key];
      }
    },
    snapshot: () => ({ ...value }),
    changes(before) {
      const patch = {};
      for (const key of keys) if (value[key] !== before[key]) patch[key] = value[key];
      return patch;
    },
  };
  return value;
}
// Wrap a pure, synchronous drawing calculation once. Pass all its inputs as arguments.
// Only the latest result is kept. Replace object inputs instead of mutating them in place.
function widgetMemo(compute) {
  let last, value;
  return (...args) => {
    if (!last || args.length !== last.length || args.some((v, i) => !Object.is(v, last[i]))) {
      value = compute(...args);
      last = args;
    }
    return value;
  };
}
// Setting textContent replaces the text node even if the string is identical.
const widgetMarkup = new WeakMap();
const widgetStyles = new WeakMap();
const widgetImages = new WeakMap();
const _pendingImages = [];
const widgetDOM = {
  text(el, value) {
    const text = String(value ?? "");
    if (el.textContent !== text) el.textContent = text;
  },
  style(el, property, value) {
    const text = String(value);
    // CSSOM rounds fractional angles and percentages when they are read back.
    let styles = widgetStyles.get(el);
    if (!styles) {
      styles = new Map();
      widgetStyles.set(el, styles);
    }
    if (styles.get(property) !== text) {
      el.style.setProperty(property, text);
      styles.set(property, text);
    }
  },
  attr(el, name, value) {
    if (el.getAttribute(name) !== value) el.setAttribute(name, value);
  },
  markup(el, html) {
    // HTML serialization can normalize SVG tags and inline styles.
    if (widgetMarkup.get(el) !== html) {
      el.innerHTML = html;
      widgetMarkup.set(el, html);
    }
  },
  image(el, src) {
    const next = String(src || "");
    if (widgetImages.get(el) === next) return;
    widgetImages.set(el, next);
    if (!next) {
      el.removeAttribute("src");
      return;
    }
    el.src = next;
    if (typeof el.decode === "function") {
      _pendingImages.push(el.decode().catch(() => {}));
    }
  },
};
function deriveTime() {
  if (DATA.now) {  // live: local wall clock from the runner's timestamp
    const d = new Date(DATA.now);
    DATA.time = [d.getHours(), d.getMinutes(), d.getSeconds()].map(v => String(v).padStart(2, "0")).join(":");
    DATA.weekday = WEEKDAYS[d.getDay()]; DATA.day = String(d.getDate()).padStart(2, "0");
    DATA.month = MONTHS[d.getMonth()]; DATA.year = String(d.getFullYear());
    const start = new Date(d.getFullYear(), 0, 1);
    const th = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 3 - (d.getDay() + 6) % 7);  // ISO 8601 week
    const week = 1 + Math.round(((th - new Date(th.getFullYear(), 0, 4)) / 864e5 - 3 + (new Date(th.getFullYear(), 0, 4).getDay() + 6) % 7) / 7);
    if (!DATA.nextLive) { DATA.next = `Week ${week}`; DATA.nextAt = `Day ${Math.floor((d - start) / 864e5) + 1} of ${d.getFullYear()}`; }
  }
  DATA.hms = DATA.time.split(":").map(Number);
}
deriveTime();
async function _flushPendingImages() {
  if (!_pendingImages.length) return;
  const batch = _pendingImages.splice(0);
  await Promise.race([Promise.allSettled(batch), new Promise(r => setTimeout(r, 250))]);
}
window.neos75SetOptions = async opts => {
  DATA.frame = null;
  const clean = pageOptions(opts && typeof opts === "object" ? opts : {});
  DATA.options = clean;
  try {
    const params = new URLSearchParams(clean);
    const qs = params.toString();
    const base = location.href.split("?")[0].split("#")[0];
    history.replaceState(null, "", qs ? `${base}?${qs}` : base);
  } catch {}
  _pendingImages.length = 0;
  if (window.render) await window.render();
  await _flushPendingImages();
};
function widgetFeed(name) {
  const row = DATA.feeds && DATA.feeds[name];
  if (!row || typeof row !== "object") return null;
  return row.state === "ready" ? (row.value ?? null) : null;
}
window.neos75Update = async d => {
  const hasFeeds = !!d && Object.hasOwn(d, "feeds");
  const prevFeeds = DATA.feeds && typeof DATA.feeds === "object" && !Array.isArray(DATA.feeds) ? DATA.feeds : null;
  Object.assign(DATA, d);
  if (hasFeeds) {
    const incoming = d.feeds;
    if (incoming === null) {
      DATA.feeds = {};
    } else if (incoming && typeof incoming === "object" && !Array.isArray(incoming)) {
      const merged = d.feeds_reset || !prevFeeds ? {} : { ...prevFeeds };
      for (const [topic, entry] of Object.entries(incoming)) {
        if (entry === null) delete merged[topic];
        else merged[topic] = entry;
      }
      DATA.feeds = merged;
    }
  }
  delete DATA.feeds_reset;
  DATA.frame = d?.frame ?? null;
  if (_pageState && d?.feeds?.state) _pageState.restore();
  const before = DATA.frame?.write_state && _pageState?.snapshot();
  if (!DATA.has_media) {
    Object.assign(DATA, {playing: false, artist: "", title: "", album: "", app: "", pos: 0, dur: 0,
                         artwork: "", artwork_id: "", artwork_color: ""});
  }
  deriveTime();
  _pendingImages.length = 0;
  if (window.render) await window.render();
  await _flushPendingImages();
  if (before) return {statePatch: _pageState.changes(before)};
};
