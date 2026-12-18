// The installed copy is always the trust root, even when the active desktop is external.
"use strict";
const path = require("node:path");
const fs = require("node:fs");
const crypto = require("node:crypto");
const { execFile, execFileSync } = require("node:child_process");
const { promisify } = require("node:util");
const { compareSemver } = require("../main/updater");
const isId = id => typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
const sha = /^[a-f0-9]{64}$/;
const MAX_MODULE = 256 * 1024 * 1024;

function decode(envelope, publicKey, target, version) {
  const { payload, signature } = envelope;
  if (typeof payload !== "string" || typeof signature !== "string" ||
      !crypto.verify(null, Buffer.from(payload), publicKey, Buffer.from(signature, "base64"))) {
    throw Object.assign(new Error("更新清单签名校验未通过"), { code: "ERR_UPDATER_INVALID_SIGNATURE" });
  }
  const m = JSON.parse(payload);
  if (m.schema !== 1 || m.platform !== target.platform || m.arch !== target.arch ||
      m.electron !== target.electron || m.version !== version || compareSemver(version, target.base) !== 1)
    throw Object.assign(new Error("此版本需要更新主程序，请下载完整安装包"), { code: "SHELL_INCOMPATIBLE" });
  const names = ["desktop", "pages", "art", "firmware", "runtime", "service"];
  if (target.platform === "darwin") names.push("native");
  if (Object.keys(m.modules).length !== names.length || !names.every(name => {
    const spec = m.modules[name];
    return spec && sha.test(spec.sha256) && sha.test(spec.tree) &&
      Number.isSafeInteger(spec.size) && spec.size > 0 && spec.size <= MAX_MODULE;
  })) throw new Error("更新清单不完整");
  return m;
}

function writeState(file, value) {
  const temp = file + "." + crypto.randomUUID();
  fs.writeFileSync(temp, JSON.stringify(value), { flag: "wx", mode: 0o600, flush: true });
  fs.renameSync(temp, file);
}

function createStore({ dir, baseRoot, target, publicKey, python, running = /** @type {Pick<NeosRuntime, "root" | "version" | "trial"> | null} */ (null) }) {
  const stateFile = path.join(dir, "state.json");
  const script = fs.readFileSync(path.join(__dirname, "payload.py"), "utf8");
  const args = ["-I", "-B", "-S", "-c", script];
  const opts = { encoding: /** @type {const} */ ("utf8"), windowsHide: true, timeout: 120000 };
  const run = async (...params) => (await promisify(execFile)(python, [...args, ...params], opts)).stdout;
  const rootFor = id => path.join(dir, id, "resources");
  let state = {};
  /** @type {{id: string, root: string, manifest: any, trial?: boolean, useBundledHelper: boolean} | null} */
  let active = null;
  // A verified desktop running above an older shell can prepare the next slot
  // without invoking select() twice or consuming a pending boot.
  if (running && running.root !== baseRoot) {
    const id = path.basename(path.dirname(running.root));
    if (!isId(id) || rootFor(id) !== running.root || running.trial) throw new Error("无法确认当前运行版本");
    active = { id, root: running.root, manifest: { version: running.version }, useBundledHelper: false };
    state = JSON.parse(fs.readFileSync(stateFile, "utf8"));
    if (state.base !== target.base || state.current !== id) throw new Error("当前版本已切换，请重启后更新");
  }
  const log = err => {
    try { fs.appendFileSync(path.join(dir, "startup.log"), new Date().toISOString() + " " + String(err).slice(-600) + "\n"); }
    catch { /* read-only volume */ }
  };
  const validate = (env, version) => decode(env, publicKey, target, version);
  function load(id) {
    if (!isId(id)) return null;
    const slot = path.join(dir, id);
    if (fs.lstatSync(slot).isSymbolicLink()) throw new Error("非法版本目录");
    const record = JSON.parse(fs.readFileSync(path.join(slot, "release.json"), "utf8"));
    const manifest = validate(record.envelope, record.version);
    const root = rootFor(id);
    const result = execFileSync(python, [...args, "verify", root, JSON.stringify(manifest.modules), baseRoot],
      { ...opts, stdio: "pipe" });
    return { id, root, manifest, useBundledHelper: result.trim() === "bundled" };
  }
  function persist(next) {
    writeState(stateFile, next);
    state = next;
  }
  // Persist "trying" before running any candidate code. A crash (even before ready)
  // makes the next launch go straight back to the last healthy slot.
  function select() {
    if (!fs.existsSync(stateFile)) return null;
    try {
      state = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      if (state.base !== target.base) { state = {}; return null; }
      if (state.trying) persist({ ...state, trying: null });
      if (state.pending) {
        const id = state.pending;
        persist({ ...state, trying: id, pending: null });
        try {
          const candidate = load(id);
          if (candidate) return active = { ...candidate, trial: true };
        } catch (err) { log(err); }
        persist({ ...state, trying: null });
      }
      for (const id of [state.current, state.previous]) {
        try {
          const slot = load(id);
          if (slot) {
            if (id !== state.current) persist({ base: target.base, current: id });
            return active = slot;
          }
        } catch (err) { log(err); }
      }
    } catch (err) { log(err); }
    state = {};
    return null;
  }
  function commit() {
    if (!active?.trial) return;
    persist({ base: target.base, current: active.id, previous: state.current });
    active.trial = false;
    for (const id of fs.readdirSync(dir)) {
      if (isId(id) && id !== state.current && id !== state.previous)
        fs.promises.rm(path.join(dir, id), { recursive: true, force: true }).catch(log);
    }
  }
  async function prepare(envelope, version, download, signal) {
    const manifest = validate(envelope, version);
    if (compareSemver(version, active?.manifest.version || target.base) !== 1) throw new Error("拒绝回退版本");
    const source = active?.root || baseRoot;
    const mode = active ? "active" : "base";
    const hashes = JSON.parse(await run("inspect", source, mode));
    const required = Object.entries(manifest.modules).filter(([key, spec]) => hashes[key] !== spec.tree);
    const id = crypto.randomBytes(16).toString("hex");
    const slot = path.join(dir, id);
    const downloads = path.join(slot, "downloads");
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    fs.mkdirSync(slot);
    try {
      fs.mkdirSync(downloads);
      signal.throwIfAborted();
      const indexes = JSON.stringify(manifest.files?.schema === 1 ? manifest.files.indexes : {});
      await download(required, downloads, async () =>
        JSON.parse(await run("plan", source, mode, downloads, indexes)));
      signal.throwIfAborted();
      await run("stage", source, mode, rootFor(id), downloads, JSON.stringify(manifest.modules), indexes);
      signal.throwIfAborted();
      fs.rmSync(downloads, { recursive: true });
      writeState(path.join(slot, "release.json"), { envelope, version });
      return () => persist({ base: target.base, current: active?.id, previous: state.previous, pending: id });
    } catch (err) {
      await fs.promises.rm(slot, { recursive: true, force: true }).catch(log);
      throw err;
    }
  }
  return { select, commit, prepare, validate, log, target, fileUpdates: true };
}

module.exports = { createStore, decode };
