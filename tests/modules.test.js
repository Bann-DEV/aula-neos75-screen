"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { createStore } = require("../app/shell/store");
const { createUpdater } = require("../app/main/updater");
const { stageRelease } = require("../app/main/modules");

const root = path.join(__dirname, "..");
const python = path.join(root, "sdk/.venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const script = path.join(root, "app/shell/payload.py");

function fixture(t, platform = "darwin") {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-版本 test-"));
  t.after(() => fs.rmSync(home, { recursive: true, force: true, maxRetries: 4 }));
  const { privateKey, publicKey } = crypto.generateKeyPairSync("ed25519");
  const baseRoot = path.join(home, "base");
  const dir = path.join(home, "slots");
  const target = { platform, arch: "arm64", base: "1.0.0", electron: "45.2.3" };
  const open = () => createStore({ dir, baseRoot, target, publicKey, python });
  const write = (name, data) => {
    const file = path.join(baseRoot, name);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, data);
  };
  for (const file of ["app.asar", "build-info.json", "design/vendor/font", "sdk/test.py", "flasher/tools/a",
    "python/bin/python3", "python/Lib/site-packages/neos75screen/cli.py", "helpers/Neos75Helper"])
    write(file, "base");
  if (platform === "win32") fs.rmSync(path.join(baseRoot, "helpers"), { recursive: true });
  if (platform === "darwin" && process.platform !== "win32") {
    write("helpers/Framework/Versions/A/Resources/asset", "native");
    fs.symlinkSync("A", path.join(baseRoot, "helpers/Framework/Versions/Current"));
    fs.symlinkSync("Versions/Current/Resources", path.join(baseRoot, "helpers/Framework/Resources"));
  }
  function release(version) {
    write("app.asar", version);
    const stem = "Neos75Screen-" + version + "-" + platform + "-arm64";
    const modules = JSON.parse(execFileSync(python, ["-I", "-B", "-S", script, "pack", baseRoot, path.join(home, stem)]));
    write("app.asar", "base");
    const payload = JSON.stringify({ schema: 1, ...target, version, modules });
    const envelope = { payload, signature: crypto.sign(null, Buffer.from(payload), privateKey).toString("base64") };
    const tag = "v" + version;
    fs.writeFileSync(path.join(home, stem + "-modules.txt"), JSON.stringify(envelope));
    const full = platform === "darwin" ? "Neos75Screen-" + version + "-arm64.dmg" : "Neos75Screen-Setup-" + version + "-arm64.exe";
    const assets = fs.readdirSync(home).filter(n => n.startsWith(stem)).concat(full)
      .map(name => ({ name, browser_download_url: "https://github.com/Tsukumi233/aula-neos75-screen/releases/download/" + tag + "/" + name }));
    return { version, envelope, stem, tag, release: { tag_name: tag, assets } };
  }
  const fetched = [];
  const fetcher = async url => {
    const name = path.basename(url);
    fetched.push(name);
    return new Response(fs.readFileSync(path.join(home, name)));
  };
  const stage = (store, plan, override = {}) => stageRelease({ store, plan, version: plan.version, fetcher,
    signal: new AbortController().signal, assetUrl: (_, name) => "https://github.com/" + name, progress() {}, ...override });
  return { home, open, release, stage, fetched, fetcher, target, write };
}

test("signed modules reuse installed resources, keep helper identity, roll back unconfirmed boots and tampering", async t => {
  const f = fixture(t);
  const a = f.release("1.0.1");
  const s = f.open();
  assert.equal(s.select(), null);
  const activate = await f.stage(s, a);
  assert.deepEqual(f.fetched, [a.stem + "-desktop.n75"]);
  assert.equal(f.open().select(), null);
  activate();
  const trial = f.open();
  const first = trial.select();
  assert.equal(first.trial, true);
  assert.equal(first.useBundledHelper, true);
  trial.commit();
  const b = f.release("1.0.2");
  (await f.stage(trial, b))();
  assert.equal(f.open().select().manifest.version, b.version);
  const rollback = f.open();
  assert.equal(rollback.select().manifest.version, a.version);
  (await f.stage(rollback, b))();
  const second = f.open();
  const slot = second.select();
  second.commit();
  fs.writeFileSync(path.join(slot.root, "python", "shadow.py"), "unexpected");
  assert.equal(f.open().select().id, first.id);
  fs.writeFileSync(path.join(first.root, "app.asar"), "tampered");
  assert.equal(f.open().select(), null);
});

test("reject forged, mismatched, downgraded and broken artifacts without modifying the active slot", async t => {
  const f = fixture(t);
  const s = f.open();
  const plan = f.release("2.0.0-beta.1");
  assert.throws(() => s.validate({ ...plan.envelope, payload: plan.envelope.payload + " " }, plan.version), /签名/);
  assert.throws(() => s.validate(plan.envelope, "2.0.0"));
  for (const [field, value] of Object.entries({ arch: "x64", platform: "win32", electron: "46", base: "2.0.0" })) {
    const old = f.target[field];
    f.target[field] = value;
    assert.throws(() => s.validate(plan.envelope, plan.version));
    f.target[field] = old;
  }
  await assert.rejects(f.stage(s, plan, { fetcher: async () => new Response("bad") }), /校验/);
  await assert.rejects(f.stage(s, plan, { signal: AbortSignal.abort() }), /abort/i);
  assert.equal(f.open().select(), null);
});

test("packaged macOS checks release, blocks flashing, retries mirror and switches only after service shutdown", async t => {
  const f = fixture(t);
  const plan = f.release("1.0.1");
  const calls = [];
  let busy = true;
  const updater = createUpdater({
    fs, path, processObj: { arch: "arm64" }, MAC: true, WINDOWS: false, PACKAGED: true, FAKE: false, SHOTS: null,
    runtime: { store: f.open() }, app: { getVersion: () => "1.0.0" }, dataDir: () => f.home,
    net: { fetch: url => {
      if (url.startsWith("https://github.com/") && url.endsWith(".n75")) throw new Error("ECONNRESET");
      return f.fetcher(url);
    } },
    callFetchJsonHttps: async () => [plan.release],
    getWindow: () => null, isFirmwareLockActive: () => busy, setQuitting() {},
    stopService: async () => { assert.equal(f.open().select(), null); calls.push("stop"); },
    restart: () => calls.push("restart"),
  });
  const info = await updater.checkForUpdates();
  assert.equal(info.autoUpdateKind, "modules", JSON.stringify(info));
  assert.ok(info.downloadUrl.endsWith(".dmg"));
  assert.equal((await updater.startInAppUpdate()).ok, false);
  busy = false;
  const result = await updater.startInAppUpdate();
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.deepEqual(calls, ["stop", "restart"]);
  assert.equal(f.open().select().manifest.version, plan.version);
});

test("Windows prefers signed modules over NSIS and fails closed on a forged manifest", async t => {
  const f = fixture(t, "win32");
  const plan = f.release("1.0.1");
  let forged = false;
  const updater = createUpdater({
    fs, path, processObj: { arch: "arm64" }, MAC: false, WINDOWS: true, PACKAGED: true, FAKE: false, SHOTS: null,
    runtime: { store: f.open() }, app: { getVersion: () => "1.0.0" }, dataDir: () => f.home,
    net: { fetch: url => forged ? new Response(JSON.stringify({ ...plan.envelope, signature: "bad" })) : f.fetcher(url) },
    callFetchJsonHttps: async () => [plan.release], getUpdateSource: () => "github", getWindow: () => null,
    loadAutoUpdater: () => { throw Error("should not query NSIS"); },
  });
  assert.equal((await updater.checkForUpdates()).autoUpdateKind, "modules");
  forged = true;
  const failed = await updater.checkForUpdates({ force: true });
  assert.equal(failed.canAutoUpdate, false);
  assert.ok(failed.downloadUrl.endsWith(".exe"));
});
