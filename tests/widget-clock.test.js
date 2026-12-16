const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const read = name => fs.readFileSync(path.join(__dirname, "../design", name), "utf8");

function runtime() {
  const ctx = vm.createContext({
    URL, URLSearchParams, setTimeout,
    location: { search: "", href: "file:///design/neos/page.html" },
    history: { replaceState() {} },
    document: {
      currentScript: { src: "file:///design/widgets/data.js" },
      querySelector: () => null,
      body: { dataset: { status: "off", pill: "off" } },
    },
  });
  ctx.window = ctx;
  vm.runInContext(read("widgets/data.js"), ctx);
  return ctx;
}

test("the page clock counts only valid active frames and honors an optional cap", async () => {
  const ctx = runtime();
  assert.equal(ctx.widgetFrameMs(), 0);
  for (const dt_ms of [0, -5, NaN, Infinity, "25", undefined]) {
    await ctx.neos75Update({ frame: { active: true, dt_ms } });
    assert.equal(ctx.widgetFrameMs(), 0);
  }
  await ctx.neos75Update({ frame: { active: false, dt_ms: 200 } });
  assert.equal(ctx.widgetFrameMs(), 0);
  await ctx.neos75Update({ frame: { active: true, dt_ms: 100.5 } });
  assert.equal(ctx.widgetFrameMs(), 100.5);
  assert.equal(ctx.widgetFrameMs(64), 64);
  assert.equal(ctx.widgetFrameMs(0), 0);
  await ctx.neos75SetOptions({});
  assert.equal(ctx.widgetFrameMs(), 0);
});

test("status decoration preserves the page's render promise on live and option updates", async () => {
  const ctx = runtime();
  const pending = Promise.resolve("painted");
  ctx.render = () => pending;
  vm.runInContext(read("neos/status.js"), ctx);
  assert.equal(ctx.render(), pending);
  // Both entry points must observe an asynchronous page failure.
  const ctx2 = runtime();
  ctx2.render = async () => { throw new Error("render failed"); };
  vm.runInContext(read("neos/status.js"), ctx2);
  await assert.rejects(ctx2.neos75Update({}), /render failed/);
  await assert.rejects(ctx2.neos75SetOptions({}), /render failed/);
});

test("Hi-Fi peaks fall 30 pixels per active second independent of capture rate", async () => {
  const ctx = runtime();
  const element = () => ({
    children: [],
    append(...items) { this.children.push(...items); },
    appendChild(el) { this.children.push(el); },
    style: { setProperty(key, value) { this[key] = value; } },
  });
  ctx.document.createElement = element;
  for (const id of ["spec", "scale", "artImg", "state", "title", "artist", "play"]) ctx[id] = element();
  ctx.music = { cover() {}, line() {}, progress() {} };
  const script = read("neos/neos_hifi_player.html").match(/<script>([\s\S]*?)<\/script>/)[1];
  vm.runInContext(script, ctx);
  const peak = ctx.spec.children[0].children[1].style;
  const tick = (dt_ms, value, active = true) => ctx.neos75Update({ spec: [value], frame: { active, dt_ms } });
  for (const fps of [10, 20, 50]) {
    await tick(0, 1);
    assert.equal(peak.bottom, "82px");
    for (let i = 0; i < fps; i++) await tick(1000 / fps, 0);
    assert.equal(peak.bottom, "52px");
  }
  await tick(5000, 0, false);
  await tick(100, 0);
  assert.equal(peak.bottom, "49px");
  await tick(0, 0);
  assert.equal(peak.display, "none");
});

test("widgetMemo keeps only the last successful argument list per calculation", () => {
  const { widgetMemo } = runtime();
  const compute = widgetMemo((...args) => {
    if (args[0] === "bad") throw new Error("bad input");
    return { args };
  });
  const source = {};
  const first = compute(source, NaN);
  assert.equal(compute(source, NaN), first);
  assert.throws(() => compute("bad"), /bad input/);
  assert.equal(compute(source, NaN), first);
  assert.notEqual(compute({}, NaN), first);
  assert.notEqual(compute(source, NaN), first);
  assert.notEqual(compute(source), compute(source, undefined));
});

function chartPage(name) {
  const ctx = runtime();
  const nodes = {};
  ctx.document.body.classList = { toggle() {} };
  ctx.document.getElementById = id => nodes[id] ??= {
    style: { setProperty(key, value) { this[key] = value; } },
    getAttribute(key) { return this[key]; },
    setAttribute(key, value) { this[key] = value; },
  };
  // Count the calculation itself, independent of widgetDOM's existing DOM write deduplication.
  let runs = 0;
  const memo = ctx.widgetMemo;
  ctx.widgetMemo = compute => memo((...args) => { runs++; return compute(...args); });
  const script = read(`neos/neos_${name}.html`).match(/<script>([\s\S]*?)<\/script>/)[1];
  vm.runInContext(script, ctx);
  return { ctx, nodes, runs: () => runs };
}

test("typing updates the needle without rebuilding ticks until the scale changes", async () => {
  const { ctx, nodes, runs } = chartPage("typing");
  const initial = nodes.pointer.transform;
  await ctx.neos75Update({ feeds: { typing: { state: "ready", value: { wpm: 60 } } } });
  assert.equal(runs(), 1);
  assert.notEqual(nodes.pointer.transform, initial);
  await ctx.neos75SetOptions({ scale: "200" });
  assert.equal(runs(), 2);
  assert.match(nodes.steps.innerHTML, />200<\/text>/);
});

test("calendar reuses the grid while the countdown changes, then handles gestures, dates and marks", async () => {
  const { ctx, nodes, runs } = chartPage("calendar");
  const now = new Date(2026, 11, 13, 12).getTime();
  const items = [{ start: now + 120000, title: "Review" }];
  const feeds = { calendar: { state: "ready", value: { days: ["2026-12-13"], items } } };
  await ctx.neos75Update({ now, feeds });
  const before = runs();
  assert.equal(nodes.countdown.textContent, "2 分钟后");
  await ctx.neos75Update({ now: now + 60000 });
  assert.equal(runs(), before);
  assert.equal(nodes.countdown.textContent, "1 分钟后");
  await ctx.neos75Update({ frame: { active: true, inputs: [{ gesture: "cw" }] } });
  assert.equal(nodes.days.innerHTML.match(/<b /g).length, 42);
  assert.match(nodes.days.innerHTML, /class="today has">13</);
  await ctx.neos75Update({ now: new Date(2026, 11, 14, 12).getTime() });
  assert.match(nodes.days.innerHTML, /class="today">14</);
  await ctx.neos75Update({ feeds: { calendar: { state: "ready", value: { days: ["2026-12-14"] } } } });
  assert.match(nodes.days.innerHTML, /class="today has">14</);
});

test("network reuses paths across feed deltas and redraws for layout, units and history", async () => {
  const { ctx, nodes, runs } = chartPage("network");
  const history = [[1, 0.5]];
  const traffic = down => ({ state: "ready", value: { down, history } });
  await ctx.neos75Update({ feeds: { traffic: traffic(1) } });
  const before = runs();
  assert.equal(nodes.upLine.d, "M432.0 123.0");
  await ctx.neos75Update({ feeds: { traffic: traffic(2) } });
  assert.equal(runs(), before);
  assert.equal(nodes.downVal.textContent, "2.0");
  await ctx.neos75SetOptions({ style: "split" });
  assert.equal(nodes.upLine.d, "M432.0 101.0");
  await ctx.neos75SetOptions({ style: "split", unit: "Mbps" });
  assert.equal(nodes.upLine.d, "M432.0 112.4");
  assert.equal(nodes.upArea.d, "M432.0 112.4L432 82L432.0 82Z");
  await ctx.neos75Update({ feeds: { traffic: { state: "ready", value: { history: [[2, 0]] } } } });
  assert.equal(nodes.upLine.d, "M432.0 82.0");
  await ctx.neos75Update({ feeds: { traffic: null } });
  assert.equal(nodes.upLine.d, "");
  assert.equal(nodes.waiting.hidden, false);
});
