// Run with node against an unpacked Resources directory. No production key, profile or HID access.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const crypto = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { createStore } = require("../app/shell/store");
const asar = require("../app/node_modules/@electron/asar");
const electron = require("../app/node_modules/electron");
const home = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-shell-"));
const baseRoot = path.resolve(process.argv[2]);
const mac = process.platform === "darwin";
const python = path.join(baseRoot, "python", mac ? "bin/python3" : "python.exe");
const target = { platform: process.platform, arch: process.arch, base: "1.0.0",
  electron: require("../app/node_modules/electron/package.json").version };
const dir = path.join(home, "versions", target.platform + "-" + target.arch);
const { privateKey, publicKey } = crypto.generateKeyPairSync("ed25519");

async function smoke() {
  const fixture = path.join(home, "fixture");
  fs.mkdirSync(fixture);
  // Load the actual packaged bootstrap with a test-only trust anchor.
  for (const rel of ["shell/start.js", "shell/store.js", "shell/payload.py", "main/updater.js"]) {
    const file = path.join(fixture, rel);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, asar.extractFile(path.join(baseRoot, "app.asar"), rel));
  }
  fs.writeFileSync(path.join(fixture, "shell/release.pub"), publicKey.export({ type: "spki", format: "pem" }));
  fs.writeFileSync(path.join(fixture, "package.json"), JSON.stringify({ name: "neos75-smoke", version: target.base }));
  fs.writeFileSync(path.join(fixture, "index.js"), `
    const {app} = require("electron");
    app.setPath("userData", process.env.NEOS75_HOME);
    Object.defineProperty(app, "isPackaged", {value: true});
    Object.defineProperty(process, "resourcesPath", {value: ${JSON.stringify(baseRoot)}});
    require("./shell/start");
  `);
  fs.writeFileSync(path.join(fixture, "main.js"), 'require("electron").app.exit(10)');
  const src = path.join(home, "candidate");
  fs.mkdirSync(src);
  fs.writeFileSync(path.join(src, "main.js"), `
    const { app, BrowserWindow } = require("electron");
    app.whenReady().then(async () => {
      const win = new BrowserWindow({show: false, webPreferences: {preload: require("path").join(__dirname,"preload.js")}});
      await win.loadFile(require("path").join(__dirname, "test.html"));
      if (await win.webContents.executeJavaScript("window.result") !== 42) return app.exit(12);
      if (process.platform === "darwin" && app.neosRuntime.helperRoot !== process.resourcesPath) return app.exit(13);
      app.neosRuntime.healthy();
      app.exit(app.neosRuntime.version === "1.0.1" && !app.neosRuntime.trial ? 0 : 11);
    }).catch(e => { console.error(e); app.exit(14); });
  `);
  fs.writeFileSync(path.join(src, "preload.js"), 'require("electron").contextBridge.exposeInMainWorld("result", 42)');
  fs.writeFileSync(path.join(src, "test.html"), "<!doctype html><title>Smoke</title>");
  const source = path.join(home, "source");
  fs.mkdirSync(source);
  for (const name of ["python", "helpers", "flasher", "sdk", "design", "build-info.json", "skill", "examples",
                      "bundled-plugins", "plugin-index.json"]) {
    const file = path.join(baseRoot, name);
    if (fs.existsSync(file)) fs.cpSync(file, path.join(source, name), { recursive: true, verbatimSymlinks: true });
  }
  await asar.createPackage(src, path.join(source, "app.asar"));
  const prefix = path.join(home, "test");
  const modules = JSON.parse(execFileSync(python, ["-I", "-B", "-S", path.join(fixture, "shell/payload.py"), "pack", source, prefix]));
  const version = "1.0.1";
  const payload = JSON.stringify({schema: 1, ...target, version, modules});
  const envelope = { payload, signature: crypto.sign(null, Buffer.from(payload), privateKey).toString("base64") };
  const store = createStore({ dir, target, baseRoot, publicKey, python });
  const activate = await store.prepare(envelope, version, async (files, dest) => {
    console.log("Changed modules:", files.map(([key]) => key));
    for (const [name] of files) fs.copyFileSync(prefix + "-" + name + ".n75", path.join(dest, name + ".n75"));
  }, new AbortController().signal);
  activate();
  for (let i = 0; i < 2; i++) {
    execFileSync(electron, [fixture], { windowsHide: true, timeout: 35000, stdio: "inherit",
      env: { ...process.env, NEOS75_HOME: home, NEOS75_FAKE: "0" } });
    if (!JSON.parse(fs.readFileSync(path.join(dir, "state.json"))).current) throw Error("not committed");
  }
  console.log("Verified isolated Electron candidate, preload, healthy commit and second launch");
}
smoke().catch(e => {
  if (fs.existsSync(path.join(dir, "startup.log"))) console.error(fs.readFileSync(path.join(dir, "startup.log"), "utf8"));
  console.error(e);
  process.exitCode = 1;
}).finally(() => fs.rmSync(home, { recursive: true, force: true, maxRetries: 5 }));
