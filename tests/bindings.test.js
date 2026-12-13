"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function setup() {
  const ctx = vm.createContext({});
  for (const name of ["keyboard", "bindings"]) {
    const file = path.resolve(__dirname, "../app/renderer", name + ".js");
    vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
  }
  const api = vm.runInContext("({ KB, KEY_POSITIONS, currentBindings, matchesBinding, screenActionBindings })", ctx);
  const map = Array.from({ length: 3 }, () => Array.from({ length: 7 }, () => Array(15).fill(1)));
  api.KB.state = { keymap: map };
  api.KB.codeMap = new Map([[0xa8, { label: "Mute", name: "静音" }]]);
  map[0][5][7] = 0x5221;
  map[1][4][11] = 0x5222;
  map[1][0][10] = map[0][6][8] = 0xa8;
  return { ...api, map };
}

test("maps only visible positions and keeps duplicate functions on distinct layers", () => {
  const { KEY_POSITIONS, map, currentBindings, matchesBinding } = setup();
  assert.ok(KEY_POSITIONS.every(p => p.cap));
  assert.equal(new Set(KEY_POSITIONS.map(p => p.row + "-" + p.col)).size, KEY_POSITIONS.length);
  map[0][4][12] = 0xa8; // hidden matrix position
  map[1][0][13] = 0x7e22;
  const rows = currentBindings(map);
  assert.ok(!rows.some(row => row.code === 0x7e22));
  const hits = rows.filter(r => matchesBinding(r, "静音"));
  assert.deepEqual(Array.from(hits, r => r.combo.join("+")), ["Fn+F10", "音量旋钮"]);
  assert.equal(hits[1].encoder, 0);
  assert.ok(matchesBinding(hits[0], "Ｆｎ ＋ F10"));
  assert.ok(!matchesBinding(hits[0], "F1"));
});

test("physical key names follow remapped layer switches and fall back for ambiguous paths", () => {
  const { map, currentBindings } = setup();
  map[2][2][3] = 0xa8;
  const chord = () => currentBindings(map).find(r => r.layer === 2).combo.join("+");
  assert.equal(chord(), "Fn+RShift+E");
  map[0][5][7] = 4;
  map[0][3][1] = 0x5221;
  assert.equal(chord(), "A+RShift+E");
  map[0][3][2] = 0x5221;
  assert.equal(chord(), "第 2 层+E");
});

test("screen control F16-F23 slots appear under the 屏幕 binding category", () => {
  const { map, currentBindings, KB } = setup();
  KB.codeMap.set(0x6b, { label: "屏确认", name: "屏幕确认（F16）" });
  map[1][5][9] = 0x6b;
  const hit = currentBindings(map).find(r => r.code === 0x6b);
  assert.ok(hit);
  assert.equal(hit.group, "屏幕");
  assert.equal(hit.combo.join("+"), "Fn+圆键");
});

test("screenActionBindings resolves Fn keys, encoder turns, PC knobs, tap dance, and fallback states", () => {
  const { KEY_POSITIONS, map, screenActionBindings } = setup();
  const encoders = Array.from({ length: 3 }, () => [
    { cw: 0xa9, ccw: 0xaa, press: 0xa8 },
    { cw: 0x7e0f, ccw: 0x7e10, press: 0xb2 },
  ]);
  // Apply the Fn-layer Screen Control Preset (F16-F23)
  map[1][5][9] = 0x6b; // Fn + 圆键 -> screen:primary
  map[1][5][8] = 0x6c; // Fn + 屏幕旋钮按下 -> screen:secondary
  encoders[1][1].press = 0x6c; // press duplicate in encoders must NOT double-count
  encoders[1][1].ccw = 0x6d; // Fn + 屏幕旋钮逆转 -> screen:prev
  encoders[1][1].cw = 0x6e;  // Fn + 屏幕旋钮顺转 -> screen:next
  map[1][1][14] = 0x6f; // Fn + Home -> screen:up
  map[1][4][8] = 0x71; // Fn + , -> screen:left
  map[1][4][9] = 0x72; // Fn + . -> screen:right

  const kbState = { keymap: map, encoders, tap_dances: [] };

  const primary = screenActionBindings(["screen:primary"], kbState, null);
  assert.equal(primary.state, "bound");
  assert.deepEqual(Array.from(primary.bindings, b => b.text), ["Fn + 圆键"]);

  const secondary = screenActionBindings(["screen:secondary"], kbState, null);
  assert.deepEqual(Array.from(secondary.bindings, b => b.text), ["Fn + 屏幕旋钮按下"]);

  // Preserves declared trigger order (screen:prev before screen:left)
  const dec = screenActionBindings(["screen:prev", "screen:left"], kbState, null);
  assert.deepEqual(Array.from(dec.bindings, b => b.text), ["Fn + 屏幕旋钮逆转", "Fn + ,"]);
  assert.equal(dec.summary, "当前绑定键位：Fn + 屏幕旋钮逆转 或 Fn + ,");

  // Base-layer direct key + PC knobmap (screen_* and page_input) rank ahead of Fn layer
  const del = KEY_POSITIONS.find(p => p.cap === "Del");
  map[0][del.row][del.col] = 0x6b; // Del -> screen:primary
  const gestures = () => Object.fromEntries(["cw", "ccw", "press", "hold_cw", "hold_ccw"].map(g => [g, { action: "default" }]));
  const knobData = {
    config: {
      enabled: true,
      screen: { ...gestures(), hold_cw: { action: "page_input" } },
      volume: { ...gestures(), press: { action: "screen_primary" } },
    },
    status: { pc_input: true, capabilities: { screen_turn: true, screen_press: true, volume_turns: true, volume_press: true } },
  };
  const primaryAll = screenActionBindings(["screen:primary"], kbState, knobData);
  assert.deepEqual(Array.from(primaryAll.bindings, b => b.text), ["Del", "音量旋钮按下", "Fn + 圆键"]);

  const incAll = screenActionBindings(["screen:next", "screen:right"], kbState, knobData);
  assert.deepEqual(Array.from(incAll.bindings, b => b.text), ["屏幕旋钮按住顺转", "Fn + 屏幕旋钮顺转", "Fn + ."]);

  // Disabled PC knobmap is ignored
  const knobOff = { ...knobData, config: { ...knobData.config, enabled: false } };
  const incNoPc = screenActionBindings(["screen:next", "screen:right"], kbState, knobOff);
  assert.deepEqual(Array.from(incNoPc.bindings, b => b.text), ["Fn + 屏幕旋钮顺转", "Fn + ."]);

  // Tap dance binding
  kbState.tap_dances = [{ index: 0, tap: 0, hold: 0, double_tap: 0x70, tap_hold: 0 }];
  map[0][5][9] = 0x5700; // 圆键 -> TD 0 (double_tap = screen:down)
  const down = screenActionBindings(["screen:down"], kbState, null);
  assert.deepEqual(Array.from(down.bindings, b => b.text), ["圆键（双击）"]);

  // Unbound, loading, unavailable, and click-only fallback states
  const emptyKb = { keymap: Array.from({ length: 2 }, () => Array.from({ length: 7 }, () => Array(15).fill(1))), encoders: [] };
  const unbound = screenActionBindings(["screen:up"], emptyKb, null);
  assert.equal(unbound.state, "unbound");
  assert.match(unbound.hint, /未绑定键位.*屏幕 ↑/);

  const loading = screenActionBindings(["screen:up"], null, null, { kbLoading: true });
  assert.equal(loading.state, "loading");
  assert.match(loading.hint, /正在读取/);

  const unavailable = screenActionBindings(["screen:up"], null, null, { kbLoading: false });
  assert.equal(unavailable.state, "unavailable");
  assert.match(unavailable.hint, /未读到键盘键位.*屏幕 ↑/);

  const clickOnly = screenActionBindings([], kbState, knobData);
  assert.equal(clickOnly.state, "click_only");
  assert.equal(clickOnly.hint, "仅点击触发");
});
