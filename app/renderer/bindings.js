"use strict";

// Keycap legends stay at their physical coordinates even after a base-layer remap.
const KEY_LEGENDS = [
  "Esc F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 F11 F12 PrtSc Ins Del",
  "` 1 2 3 4 5 6 7 8 9 0 - = Backspace Home",
  "Tab Q W E R T Y U I O P [ ] \\ End",
  "Caps A S D F G H J K L ; ' Enter PgUp",
  "LShift Z X C V B N M , . / RShift ↑ PgDn",
  "LCtrl Win LAlt Space RAlt Fn RCtrl ← ↓ →",
];
const KEY_POSITIONS = NEOS75_MAIN_ROWS.flatMap((line, i) => {
  const caps = KEY_LEGENDS[i].split(" ");
  return line.map(([row, col], j) => ({ row, col, cap: caps[j] }));
});
KEY_POSITIONS.push(
  { row: 6, col: 8, cap: "音量旋钮" }, { row: 5, col: 8, cap: "屏幕旋钮" },
  { row: 5, col: 10, cap: "上一曲" }, { row: 6, col: 9, cap: "播放/暂停" },
  { row: 6, col: 10, cap: "下一曲" }, { row: 5, col: 9, cap: "圆键" },
);
const samePosition = (a, b) => !!a && a.row === b.row && a.col === b.col;
const physicalKey = k => KEY_POSITIONS.find(p => samePosition(p, k))?.cap || "—";
const protectedBinding = code => (code >= 0x7c00 && code <= 0x7c03) || code === 0x7e22;

// Derive the chord from the actual momentary layer keys. Do not claim a fixed
// Fn combination when a layer has no direct path or several possible ones.
function layerPaths(keymap) {
  const paths = [[]];
  for (let layer = 1; layer < keymap.length; layer++) {
    const candidates = [];
    for (let parent = 0; parent < layer; parent++) {
      if (!paths[parent]) continue;
      for (const p of KEY_POSITIONS) {
        if (keymap[parent][p.row][p.col] === 0x5220 + layer)
          candidates.push([...paths[parent], p]);
      }
    }
    paths.push(candidates.length === 1 ? candidates[0] : null);
  }
  return paths;
}

function bindingCategory(code) {
  if ((code >= 0x6b && code <= 0x72) || [0x7e0e, 0x7e0f, 0x7e10, 0x7e16, 0x7e17, 0x7e18, 0x7e21, 0x7e27, 0x7e28, 0x7e29].includes(code)) return "屏幕";
  if ((code >= 0x7820 && code <= 0x782a) || code === 0x7e23) return "灯光";
  if (code >= 0x7e08 && code <= 0x7e0d && code !== 0x7e0c) return "连接";
  if (code >= 0xa5 && code <= 0xc2) return "媒体";
  if (code >= 0x100 || code >= 0xcd && code <= 0xdc) return "其他";
  return "基础键";
}

const BINDING_GROUPS = ["全部", "屏幕", "媒体", "连接", "灯光", "其他", "基础键"];

const SCREEN_ACTION_SLOTS = [
  { id: "screen:primary",   code: 0x6b, fKey: "F16", name: "屏幕确认",   knobAction: "screen_primary" },
  { id: "screen:secondary", code: 0x6c, fKey: "F17", name: "屏幕返回",   knobAction: "screen_secondary" },
  { id: "screen:prev",      code: 0x6d, fKey: "F18", name: "屏幕上一项", knobAction: "screen_prev" },
  { id: "screen:next",      code: 0x6e, fKey: "F19", name: "屏幕下一项", knobAction: "screen_next" },
  { id: "screen:up",        code: 0x6f, fKey: "F20", name: "屏幕 ↑",    knobAction: "screen_up" },
  { id: "screen:down",      code: 0x70, fKey: "F21", name: "屏幕 ↓",    knobAction: "screen_down" },
  { id: "screen:left",      code: 0x71, fKey: "F22", name: "屏幕 ←",    knobAction: "screen_left" },
  { id: "screen:right",     code: 0x72, fKey: "F23", name: "屏幕 →",    knobAction: "screen_right" },
];
const SCREEN_ACTION_BY_ID = new Map(SCREEN_ACTION_SLOTS.map(s => [s.id, s]));
const SCREEN_ACTION_BY_KNOB = new Map(SCREEN_ACTION_SLOTS.map(s => [s.knobAction, s]));
const PAGE_INPUT_TRIGGER = {
  press: "screen:primary",
  cw: "screen:next",
  hold_cw: "screen:next",
  ccw: "screen:prev",
  hold_ccw: "screen:prev",
};
const KNOB_GESTURE_TEXT = {
  press: "按下",
  ccw: "逆转",
  cw: "顺转",
  hold_ccw: "按住逆转",
  hold_cw: "按住顺转",
};

function physicalActionKey(p) {
  if (p.row === 5 && p.col === 8) return "屏幕旋钮按下";
  if (p.row === 6 && p.col === 8) return "音量旋钮按下";
  return p.cap;
}

/**
 * Resolve every active hardware / PC-knob binding for a page action's declared triggers.
 * Preserves the page's trigger order and deduplicates identical chords.
 * @param {string[] | null | undefined} triggers
 * @param {any} kbState
 * @param {any} knobData
 * @param {{ kbLoading?: boolean }} [opts]
 */
function screenActionBindings(triggers, kbState, knobData, opts = {}) {
  const slots = [];
  const seenSlots = new Set();
  for (const raw of Array.isArray(triggers) ? triggers : []) {
    if (typeof raw !== "string") continue;
    const tid = raw.trim().toLowerCase();
    const slot = SCREEN_ACTION_BY_ID.get(tid) || SCREEN_ACTION_BY_KNOB.get(tid);
    if (slot && !seenSlots.has(slot.id)) {
      seenSlots.add(slot.id);
      slots.push(slot);
    }
  }
  if (!slots.length) {
    return {
      slots: [],
      bindings: [],
      state: "click_only",
      hint: "仅点击触发",
      summary: "仅点击触发",
    };
  }

  /** @type {Map<string, Array<{ parts: string[], text: string, slotId: string, source: string, layer: number, rank: number }>>} */
  const bySlot = new Map(slots.map(s => [s.id, []]));
  const slotByCode = new Map(slots.map(s => [s.code, s]));

  // 1. VIA keymap, encoders (turns only; press lives in keymap), and tap dances
  const keymap = Array.isArray(kbState?.keymap) ? kbState.keymap : null;
  if (keymap && keymap.length) {
    const paths = layerPaths(keymap);
    const layerPrefix = layer => {
      const path = paths[layer];
      return path ? path.map(k => k.cap) : [LAYER_NAMES[layer] || `第 ${layer} 层`];
    };
    /** @type {Map<number, Array<{ fieldLabel: string, slot: typeof SCREEN_ACTION_SLOTS[number] }>>} */
    const tdHits = new Map();
    if (Array.isArray(kbState?.tap_dances)) {
      for (let i = 0; i < kbState.tap_dances.length; i++) {
        const td = kbState.tap_dances[i];
        if (!td || typeof td !== "object") continue;
        const idx = typeof td.index === "number" ? td.index : i;
        for (const [field, fieldLabel] of TD_FIELDS) {
          const hitSlot = slotByCode.get(td[field]);
          if (hitSlot) {
            if (!tdHits.has(idx)) tdHits.set(idx, []);
            tdHits.get(idx).push({ fieldLabel, slot: hitSlot });
          }
        }
      }
    }

    for (let layer = 0; layer < keymap.length; layer++) {
      const matrix = keymap[layer];
      if (!Array.isArray(matrix)) continue;
      const prefix = layerPrefix(layer);
      for (const p of KEY_POSITIONS) {
        const code = matrix[p.row]?.[p.col];
        if (code == null || code < 2) continue;
        const hitSlot = slotByCode.get(code);
        if (hitSlot) {
          const parts = [...prefix, physicalActionKey(p)];
          bySlot.get(hitSlot.id).push({
            parts,
            text: parts.join(" + "),
            slotId: hitSlot.id,
            source: "key",
            layer,
            rank: layer === 0 ? 0 : layer === 1 ? 2 : 3 + layer,
          });
        } else if (tdHits.size && code >= QK_TD && code < QK_TD + 0x100) {
          const matches = tdHits.get(code - QK_TD);
          if (matches) {
            const cap = physicalActionKey(p);
            for (const m of matches) {
              const parts = [...prefix, `${cap}（${m.fieldLabel}）`];
              bySlot.get(m.slot.id).push({
                parts,
                text: parts.join(" + "),
                slotId: m.slot.id,
                source: "td",
                layer,
                rank: 20 + layer,
              });
            }
          }
        }
      }
    }

    const encoders = Array.isArray(kbState?.encoders) ? kbState.encoders : [];
    for (let layer = 0; layer < encoders.length; layer++) {
      const encLayer = encoders[layer];
      if (!Array.isArray(encLayer)) continue;
      const prefix = layerPrefix(layer);
      for (const [enc, knobName] of [[1, "屏幕旋钮"], [0, "音量旋钮"]]) {
        const entry = encLayer[enc];
        if (!entry) continue;
        for (const [g, gText] of [["ccw", "逆转"], ["cw", "顺转"]]) {
          const hitSlot = slotByCode.get(entry[g]);
          if (hitSlot) {
            const parts = [...prefix, `${knobName}${gText}`];
            bySlot.get(hitSlot.id).push({
              parts,
              text: parts.join(" + "),
              slotId: hitSlot.id,
              source: "encoder",
              layer,
              rank: layer === 0 ? 0 : layer === 1 ? 2 : 3 + layer,
            });
          }
        }
      }
    }
  }

  // 2. PC-side knob actions (direct screen_* slots + page_input fallback)
  const knobCfg = knobData?.config;
  if (knobCfg?.enabled) {
    const caps = knobData.status && typeof knobCapabilities === "function"
      ? knobCapabilities(knobData.status)
      : null;
    for (const [knobId, knobName] of [["screen", "屏幕旋钮"], ["volume", "音量旋钮"]]) {
      const gestures = knobCfg[knobId];
      if (!gestures) continue;
      for (const gesture of ["press", "ccw", "cw", "hold_ccw", "hold_cw"]) {
        const action = gestures[gesture]?.action;
        if (!action || action === "default" || action === "none") continue;
        if (caps && typeof supportsGesture === "function" && !supportsGesture(caps, knobId, gesture)) continue;
        let matchedSlot = SCREEN_ACTION_BY_KNOB.get(action);
        if (!matchedSlot && action === "page_input") {
          const mappedId = PAGE_INPUT_TRIGGER[gesture];
          if (mappedId) matchedSlot = SCREEN_ACTION_BY_ID.get(mappedId);
        }
        if (matchedSlot && bySlot.has(matchedSlot.id)) {
          const parts = [`${knobName}${KNOB_GESTURE_TEXT[gesture]}`];
          bySlot.get(matchedSlot.id).push({
            parts,
            text: parts.join(" + "),
            slotId: matchedSlot.id,
            source: "knob_pc",
            layer: 0,
            rank: 1,
          });
        }
      }
    }
  }

  const bindings = [];
  const seenText = new Set();
  for (const slot of slots) {
    const list = bySlot.get(slot.id) || [];
    list.sort((a, b) => a.rank - b.rank);
    for (const item of list) {
      if (seenText.has(item.text)) continue;
      seenText.add(item.text);
      bindings.push({ parts: item.parts, text: item.text, slotId: item.slotId, source: item.source, layer: item.layer });
    }
  }

  const slotNames = slots.map(s => s.name).join(" / ");
  if (bindings.length) {
    return {
      slots,
      bindings,
      state: "bound",
      hint: "",
      summary: `当前绑定键位：${bindings.map(b => b.text).join(" 或 ")}`,
    };
  }
  if (opts.kbLoading) {
    return {
      slots,
      bindings: [],
      state: "loading",
      hint: "正在读取键盘键位…",
      summary: "正在读取键盘键位…",
    };
  }
  if (!keymap) {
    return {
      slots,
      bindings: [],
      state: "unavailable",
      hint: `未读到键盘键位 · 对应「${slotNames}」`,
      summary: `未读到键盘键位 · 对应「${slotNames}」`,
    };
  }
  return {
    slots,
    bindings: [],
    state: "unbound",
    hint: `未绑定键位 · 可在「按键映射」绑定「${slotNames}」`,
    summary: `未绑定键位 · 可在「按键映射」绑定「${slotNames}」`,
  };
}

function currentBindings(keymap) {
  const paths = layerPaths(keymap);
  const rows = [];
  for (const [layer, matrix] of keymap.entries()) {
    const path = paths[layer];
    for (const p of KEY_POSITIONS) {
      const code = matrix[p.row][p.col];
      if (code == null || code < 2 || protectedBinding(code)) continue;
      const prefix = path ? path.map(k => k.cap) : ["第 " + layer + " 层"];
      const encoder = p.row === 6 && p.col === 8 ? 0 : p.row === 5 && p.col === 8 ? 1 : undefined;
      const group = bindingCategory(code);
      rows.push({ ...p, layer, code, encoder, group, path, combo: [...prefix, p.cap] });
    }
  }
  return rows.sort((a, b) => BINDING_GROUPS.indexOf(a.group) - BINDING_GROUPS.indexOf(b.group)
    || (a.layer === 1 ? -1 : a.layer) - (b.layer === 1 ? -1 : b.layer));
}

function matchesBinding(item, query) {
  const q = query.normalize("NFKC").toLowerCase().trim();
  const keys = item.combo.map(k => k.toLowerCase());
  const action = bindingName(item.code);
  const label = describe(item.code).label;
  if (/^[a-z]$|^f\d+$/.test(q)) return keys.includes(q) || label.toLowerCase() === q;
  if (q.includes("+") && !q.endsWith("+")) {
    const chord = q.replace(/[\s+]/g, "");
    return [keys.join(""), action, label].some(s => s.toLowerCase().replace(/[\s+]/g, "") === chord);
  }
  const text = [item.group, LAYER_NAMES[item.layer], ...keys, action, label].join(" ").toLowerCase();
  return q.split(/\s+/).every(word => text.includes(word));
}

function openBinding(item, exchange) {
  if (KB.busy) return;
  const origin = item.origin || { scroll: $("#views").scrollTop, layer: KB.layer,
    id: item.layer + "-" + item.row + "-" + item.col };
  KB.layer = item.layer;
  KB.pickerQuery = "";
  KB.target = exchange ? { kind: "swap", first: item, second: null, origin } : { ...item, kind: "key", origin };
  renderKb();
  $("#views").scrollTop = 0;
  if (exchange) $('.view.active [data-key="' + item.row + "-" + item.col + '"]')?.focus({ preventScroll: true });
}

function returnToBindings(target) {
  const { origin } = target;
  KB.target = null;
  if (origin) KB.layer = origin.layer;
  renderKb();
  if (!origin) {
    $(`.view.active [data-key="${target.row}-${target.col}"]`)?.focus({ preventScroll: true });
    return;
  }
  $("#views").scrollTop = origin.scroll;
  const button = target.kind === "swap" ? ".binding-swap" : ".binding-edit";
  $(`.view.active [data-binding="${origin.id}"] ${button}`)?.focus({ preventScroll: true });
}

function positionBindings(t) {
  const bar = el("div", "position-bindings");
  const paths = layerPaths(KB.state.keymap);
  KB.state.keymap.forEach((layer, i) => {
    const code = layer[t.row][t.col];
    if (i === KB.layer || code <= 1 || protectedBinding(code)) return;
    if (!bar.childElementCount) bar.append(el("span", "dim", "同一键位"));
    const chord = paths[i] ? [...paths[i].map(k => k.cap), physicalKey(t)].join(" + ") : LAYER_NAMES[i];
    const b = el("button", "pill", chord + " · " + bindingName(code));
    b.onclick = () => openBinding({ ...t, layer: i, code }, false);
    bar.append(b);
  });
  return bar;
}

function bindingList(stage, selected) {
  const rows = currentBindings(KB.state.keymap);
  const box = el("section", "bindings");
  const tools = el("div", "binding-tools");
  const tabs = el("div", "seg");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "功能分类");
  const search = el("input", "field key-find");
  search.type = "search";
  search.value = KB.bindingQuery;
  search.placeholder = "查找功能或按键，如静音、Fn + Z";
  search.setAttribute("aria-label", "跨层查找当前绑定");
  const result = el("div", "binding-results");
  const status = el("span", "visually-hidden");
  status.setAttribute("role", "status");
  const header = el("div", "binding-columns dim");
  for (const text of ["功能", "当前按键", "操作"]) header.append(el("span", null, text));
  const toggle = el("button", "pill ghost binding-toggle");
  toggle.setAttribute("aria-controls", stage.id);
  function updateToggle() {
    stage.hidden = KB.keyboardCollapsed;
    toggle.setAttribute("aria-expanded", String(!stage.hidden));
    toggle.textContent = stage.hidden ? "展开键盘" : "收起键盘";
    toggle.prepend(icon(stage.hidden ? "M6 9l6 6 6-6" : "M6 15l6-6 6 6"));
  }
  toggle.onclick = () => {
    const views = $("#views");
    const before = box.offsetTop;
    const scroll = views.scrollTop;
    KB.keyboardCollapsed = !KB.keyboardCollapsed;
    updateToggle();
    views.scrollTop = stage.hidden ? scroll + box.offsetTop - before : 0;
  };
  updateToggle();
  tools.append(tabs, search, toggle, status);
  const sticky = el("div", "binding-header");
  sticky.append(tools, header);
  box.append(sticky, result);
  const keys = new Map([...stage.querySelectorAll("[data-key]")].map(b => [b.dataset.key, b]));
  function highlight(item) {
    for (const key of keys.values()) key.classList.remove("match");
    if (!item) return;
    for (const k of [...(item.path || []), item]) keys.get(k.row + "-" + k.col)?.classList.add("match");
  }
  for (const group of BINDING_GROUPS) {
    const tab = el("button", "pill", group);
    tab.onclick = () => { KB.bindingGroup = group; draw(); };
    tabs.append(tab);
  }
  function draw() {
    const scrolled = box.isConnected && box.getBoundingClientRect().top < $("#views").getBoundingClientRect().top;
    for (const tab of tabs.children) {
      const active = KB.bindingGroup === tab.textContent;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-pressed", String(active));
    }
    const q = KB.bindingQuery.trim();
    const matches = rows.filter(r => (KB.bindingGroup === "全部" || r.group === KB.bindingGroup)
      && (!q || matchesBinding(r, q)));
    const preview = !selected && q ? matches[0] : null;
    highlight(preview);
    result.replaceChildren();
    status.textContent = "找到 " + matches.length + " 个绑定";
    if (!matches.length) {
      result.append(el("div", "binding-empty dim", "没有匹配的绑定，试试其他功能或按键。"));
    }
    for (const item of matches) {
      const row = el("div", "binding-row");
      row.dataset.binding = item.layer + "-" + item.row + "-" + item.col;
      const action = bindingName(item.code);
      const edit = el("button", "binding-edit");
      const shortcut = el("span", "binding-chord");
      for (const name of item.combo) {
        if (shortcut.childElementCount) shortcut.append(" + ");
        shortcut.append(el("kbd", null, name));
      }
      edit.append(el("span", null, action), shortcut);
      edit.onclick = () => openBinding(item, false);
      const swap = el("button", "pill ghost binding-swap", "换键");
      swap.prepend(icon("M3 7h17l-4-4M21 17H4l4 4"));
      swap.setAttribute("aria-label", "交换" + action + "的键位 " + item.combo.join(" + "));
      swap.onclick = () => openBinding(item, true);
      row.onmouseenter = () => highlight(item);
      row.onmouseleave = () => highlight(preview);
      row.addEventListener("focusin", () => highlight(item));
      row.addEventListener("focusout", () => highlight(preview));
      row.append(edit, swap);
      result.append(row);
    }
    if (scrolled) box.scrollIntoView({ block: "start" });
  }
  search.oninput = () => { KB.bindingQuery = search.value; draw(); };
  search.onkeydown = e => {
    if (e.key === "Enter" && !e.isComposing) result.querySelector(".binding-edit")?.click();
    if (e.key === "Escape" && search.value) e.stopPropagation();
  };
  draw();
  return box;
}

function swapPanel(swap) {
  const { first, second } = swap;
  const box = el("div", "panel swap-preview");
  const detail = el("div");
  detail.setAttribute("role", "status");
  const source = first.combo.join(" + ");
  const name = bindingName(first.code);
  if (second) {
    const dest = [...first.combo.slice(0, -1), physicalKey(second)].join(" + ");
    detail.append(el("h3", null, source + "  ⇄  " + dest));
    for (const [cap, oldCode, newCode] of [[source, first.code, second.code], [dest, second.code, first.code]]) {
      const line = el("div", "swap-line");
      line.append(el("span", null, cap), el("span", "dim", bindingName(oldCode)), icon("M4 12h16m-6-6 6 6-6 6"),
        el("span", "swap-new", bindingName(newCode)));
      detail.append(line);
    }
  } else {
    detail.append(el("h3", null, name + " · " + source));
    detail.append(el("p", "dim", "在上方键盘选择同一层的另一个键，两个键的功能将互换。"));
  }
  const cancel = el("button", "pill ghost swap-cancel", "取消");
  cancel.onclick = () => { if (!KB.busy) returnToBindings(swap); };
  const save = el("button", "pill primary", "确认互换并写入");
  save.disabled = !second || second.code === first.code || KB.busy;
  save.onclick = async () => {
    if (KB.busy || !second) return;
    KB.busy = save.disabled = cancel.disabled = true;
    const slot = ({ row, col, code }) => ({ row, col, code });
    try {
      await api("PUT", "/api/keyboard/via/swap", { layer: first.layer, first: slot(first), second: slot(second) });
      for (const [target, code] of [[first, second.code], [second, first.code]]) {
        KB.state.keymap[first.layer][target.row][target.col] = code;
        if (target.encoder != null) KB.state.encoders[first.layer][target.encoder].press = code;
      }
      if (typeof renderScreenActions === "function") renderScreenActions();
      toast("已交换键位");
    } catch (err) {
      toast(errMessage(err), true);
      await loadKeyboard(true);
    } finally {
      KB.busy = false;
      if (KB.target === swap) returnToBindings(swap);
      else renderKb();
    }
  };
  box.append(detail, cancel, save);
  return box;
}
