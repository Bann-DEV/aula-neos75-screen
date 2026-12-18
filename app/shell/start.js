"use strict";
const { app } = require("electron");
const path = require("node:path");
const fs = require("node:fs");
const { createStore } = require("./store");

function start() {
  if (!app.isPackaged || process.env.NEOS75_FAKE === "1" ||
      process.argv.some(a => a === "--fake" || a.startsWith("--shots=") || a === "--quit")) {
    return require("../main.js");
  }

  const mac = process.platform === "darwin";
  const data = process.env.NEOS75_HOME || path.join((!mac && process.env.APPDATA) || app.getPath("appData"), "neos75screen");
  // The lock must be acquired before consuming a pending slot. Match configurePaths in main.
  if (mac) {
    fs.mkdirSync(data, { recursive: true });
    app.setPath("userData", data);
  }
  if (!app.requestSingleInstanceLock()) return app.quit();
  const target = { base: app.getVersion(), platform: process.platform, arch: process.arch, electron: process.versions.electron };
  const baseRoot = process.resourcesPath;
  const store = createStore({
    target, baseRoot,
    dir: path.join(data, "versions", target.platform + "-" + target.arch),
    python: path.join(baseRoot, "python", mac ? "bin/python3" : "python.exe"),
    publicKey: fs.readFileSync(path.join(__dirname, "release.pub")),
  });
  const slot = store.select();
  let timer;
  const rollback = error => {
    if (!slot?.trial) return;
    store.log(error);
    clearTimeout(timer);
    app.relaunch({ args: [] });
    app.exit(1);
  };
  // Pass capabilities in memory only. Never accept a code directory from argv, IPC or the environment.
  app.neosRuntime = {
    store, root: slot?.root || baseRoot, version: slot?.manifest.version || target.base,
    helperRoot: slot?.useBundledHelper ? baseRoot : slot?.root || baseRoot,
    trial: !!slot?.trial, rollback,
    healthy() {
      if (!slot?.trial) return;
      clearTimeout(timer);
      try { store.commit(); this.trial = false; } catch (err) { rollback(err); }
    },
  };
  if (slot?.trial) timer = setTimeout(() => rollback(new Error("新版启动超时")), 90000);
  try {
    require(slot ? path.join(slot.root, "app.asar", "main.js") : "../main.js");
  } catch (err) {
    if (!slot?.trial) throw err;
    rollback(err);
  }
}
start();
