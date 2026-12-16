const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const { SIBLINGS, ensurePackagedCustomDir } = require("../app/main/custom-dir");

const WIN_POWERSHELL = path.join(
  process.env.SystemRoot || "C:\\Windows",
  "System32",
  "WindowsPowerShell",
  "v1.0",
  "powershell.exe",
);

function createFakeBundledDesign(resourcesRoot, marker) {
  const design = path.join(resourcesRoot, "design");
  for (const name of SIBLINGS) {
    const dir = path.join(design, name);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, `${name}.txt`), `${name}:${marker}`, "utf8");
  }
  const bundledCustom = path.join(design, "custom");
  fs.mkdirSync(bundledCustom, { recursive: true });
  fs.writeFileSync(path.join(bundledCustom, "README.md"), `bundled readme ${marker}`, "utf8");
  return design;
}

function loadPackagedMain({ isPackaged = true, platform = process.platform, resourcesPath, homeDir, env = {} }) {
  const appDir = path.join(__dirname, "../app");
  const handlers = new Map();
  const electron = {
    app: {
      isPackaged,
      getVersion: () => "1.7.0",
      getPath: () => homeDir,
      setPath() {},
      getLoginItemSettings: () => ({ wasOpenedAtLogin: false, openAtLogin: false }),
      setLoginItemSettings() {},
      requestSingleInstanceLock: () => false,
      on() {},
      quit() {},
      exit() {},
    },
    ipcMain: { handle: (name, handler) => handlers.set(name, handler) },
    nativeTheme: { shouldUseDarkColors: true, on() {} },
    net: null,
  };
  const context = vm.createContext({
    __dirname: appDir,
    URL,
    Buffer,
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    process: {
      platform,
      arch: process.arch,
      pid: process.pid,
      resourcesPath,
      execPath: platform === "win32"
        ? path.join(path.dirname(resourcesPath), "Neos75Screen.exe")
        : path.join(resourcesPath, "Neos75Screen"),
      argv: [],
      env: { NEOS75_HOME: homeDir, ...env },
      kill: process.kill.bind(process),
    },
    require: name => (name === "electron" ? electron : require(name)),
  });
  vm.runInContext(fs.readFileSync(path.join(appDir, "main.js"), "utf8"), context);
  return { context, handlers };
}

function extractNshPowerShellCommands() {
  const nsh = fs.readFileSync(path.join(__dirname, "../app/installer.nsh"), "utf8");
  const commands = [];
  for (const line of nsh.split(/\r?\n/)) {
    if (!line.includes("nsExec::Exec") || !line.includes("-Command")) continue;
    const m = line.match(/-Command "([^"]+)"/);
    assert.ok(m, `Expected -Command "..." on line: ${line}`);
    commands.push(m[1].replace(/\$\$/g, "$"));
  }
  return commands;
}

test("ensurePackagedCustomDir creates sibling links, preserves user pages, and retargets on install move", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-customdir-"));
  const dataDir = path.join(tmp, "appdata");
  const resV1 = path.join(tmp, "install-v1", "resources");
  const resV2 = path.join(tmp, "install-v2", "resources");
  try {
    createFakeBundledDesign(resV1, "v1");
    createFakeBundledDesign(resV2, "v2");

    // Pre-populate a user page before first startup
    const customV1 = ensurePackagedCustomDir({ dataDir, resourcesRoot: resV1 });
    assert.equal(customV1, path.join(dataDir, "design", "custom"));
    assert.equal(fs.readFileSync(path.join(customV1, "README.md"), "utf8"), "bundled readme v1");
    fs.writeFileSync(path.join(customV1, "my_page.html"), "<html>mine</html>", "utf8");
    fs.writeFileSync(path.join(customV1, "README.md"), "user edited readme", "utf8");

    // Relative links from design/custom to ../neos, ../widgets, ../official, ../vendor must resolve
    for (const name of SIBLINGS) {
      const link = path.join(dataDir, "design", name);
      assert.equal(fs.lstatSync(link).isSymbolicLink(), true, `${name} should be a link/junction`);
      assert.equal(fs.readFileSync(path.join(customV1, "..", name, `${name}.txt`), "utf8"), `${name}:v1`);
    }

    // Relocate installation to resV2 and delete resV1 (simulating NSIS upgrade + RMDir /r $INSTDIR)
    fs.rmSync(path.dirname(resV1), { recursive: true, force: true });
    const customV2 = ensurePackagedCustomDir({ dataDir, resourcesRoot: resV2 });
    assert.equal(customV2, customV1);
    assert.equal(fs.readFileSync(path.join(customV2, "my_page.html"), "utf8"), "<html>mine</html>");
    assert.equal(fs.readFileSync(path.join(customV2, "README.md"), "utf8"), "user edited readme");
    for (const name of SIBLINGS) {
      assert.equal(fs.readFileSync(path.join(customV2, "..", name, `${name}.txt`), "utf8"), `${name}:v2`);
    }

    // Re-running with same resourcesRoot is idempotent and does not touch non-symlink real directories
    const realSibling = path.join(dataDir, "design", "neos");
    fs.unlinkSync(realSibling);
    fs.mkdirSync(realSibling, { recursive: true });
    fs.writeFileSync(path.join(realSibling, "user_note.txt"), "keep", "utf8");
    ensurePackagedCustomDir({ dataDir, resourcesRoot: resV2 });
    assert.equal(fs.lstatSync(realSibling).isSymbolicLink(), false);
    assert.equal(fs.readFileSync(path.join(realSibling, "user_note.txt"), "utf8"), "keep");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("ensurePackagedCustomDir tolerates missing bundled directories and identical source/target", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-customdir-min-"));
  try {
    const emptyRes = path.join(tmp, "empty-res");
    const dataDir = path.join(tmp, "data");
    const custom = ensurePackagedCustomDir({ dataDir, resourcesRoot: emptyRes });
    assert.equal(fs.existsSync(custom), true);

    // Same root as dataDir must not throw ERR_FS_CP_EINVAL
    createFakeBundledDesign(dataDir, "same");
    const sameCustom = ensurePackagedCustomDir({ dataDir, resourcesRoot: dataDir });
    assert.equal(sameCustom, custom);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("packaged Windows main.js routes NEOS75_CUSTOM, info, and agentPrompt to <dataDir>/design/custom", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-main-custom-"));
  const res = path.join(tmp, "install", "resources");
  const home = path.join(tmp, "appdata");
  try {
    createFakeBundledDesign(res, "win");
    const skillDir = path.join(res, "skill");
    fs.mkdirSync(skillDir, { recursive: true });
    fs.writeFileSync(path.join(skillDir, "SKILL.md"), "---\nname: test\n---\nSkill body\n", "utf8");
    fs.writeFileSync(path.join(skillDir, "reference.md"), "ref", "utf8");
    fs.writeFileSync(path.join(skillDir, "API.md"), "api", "utf8");

    const { context, handlers } = loadPackagedMain({ isPackaged: true, platform: "win32", resourcesPath: res, homeDir: home });
    const expectedCustom = path.join(home, "design", "custom");
    const env = vm.runInContext("serviceEnv()", context);
    assert.equal(env.NEOS75_ROOT, res);
    assert.equal(env.NEOS75_CUSTOM, expectedCustom);

    const info = await handlers.get("info")();
    assert.equal(info.customDir, expectedCustom);

    const prompt = vm.runInContext("agentPrompt()", context);
    assert.match(prompt, new RegExp(`NEOS75_ROOT=${res.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
    assert.match(prompt, new RegExp(`NEOS75_CUSTOM=${expectedCustom.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
    assert.equal(fs.readFileSync(path.join(expectedCustom, "..", "neos", "neos.txt"), "utf8"), "neos:win");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});

test("the global prompt resolves the skill's nested documents in source and installed layouts", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "neos75 skill 测试 "));
  const source = path.join(__dirname, "..", ".claude", "skills", "neos75-screen");
  try {
    const res = path.join(tmp, "resources");
    createFakeBundledDesign(res, "installed");
    const bundled = path.join(res, "skill");
    fs.mkdirSync(path.join(bundled, "references"), { recursive: true });
    fs.writeFileSync(path.join(bundled, "SKILL.md"), "---\nname: test\n---\n[文档](references/new-guide.md)\n[API](API.md)");
    fs.writeFileSync(path.join(bundled, "references", "new-guide.md"), "read on demand");
    fs.writeFileSync(path.join(bundled, "API.md"), "api");
    for (const platform of ["darwin", "win32"]) {
      for (const isPackaged of [true, false]) {
        const { context } = loadPackagedMain({ isPackaged, platform, resourcesPath: res, homeDir: tmp });
        const prompt = vm.runInContext("agentPrompt()", context);
        const expected = isPackaged ? path.join(bundled, "references", "new-guide.md")
          : path.join(source, "references", "agent-usage.md");
        const linked = Array.from(prompt.matchAll(/\]\(<([^>]+\.md)>\)/g), m => m[1]);
        assert.ok(linked.includes(expected));
        assert.ok(linked.includes(vm.runInContext("resolveSkillPaths().apiDoc", context)));
        assert.ok(linked.every(p => path.isAbsolute(p) && fs.existsSync(p)));
        assert.ok(prompt.includes(vm.runInContext("pythonPath()", context)));
        assert.ok(prompt.includes(`NEOS75_HOME=${tmp}`));
        assert.ok(!prompt.includes("read on demand"));
      }
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("installer.nsh PowerShell hooks parse cleanly and migrate legacy custom pages safely on Windows", { skip: process.platform !== "win32" }, () => {
  const commands = extractNshPowerShellCommands();
  assert.equal(commands.length, 3, "installer.nsh should contain migrate, flashing.lock, and quit hooks");

  // Validate PowerShell 5.1 syntax for every inline hook in installer.nsh
  for (const cmd of commands) {
    const out = execFileSync(
      WIN_POWERSHELL,
      [
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        "$t=$null;$e=$null;[System.Management.Automation.Language.Parser]::ParseInput($env:NEOS75_TEST_PS,[ref]$t,[ref]$e)|Out-Null;if($e.Count){$e|%{$_.Message};exit 1}",
      ],
      { env: { ...process.env, NEOS75_TEST_PS: cmd }, encoding: "utf8" },
    );
    assert.equal(out.trim(), "");
  }

  const migrateCmd = commands.find(c => c.includes("NEOS75_NSIS_UNINSTKEY"));
  const lockCmd = commands.find(c => c.includes("flashing.lock"));
  assert.ok(migrateCmd && lockCmd);

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-nsis-mig-"));
  const prevInstall = path.join(tmp, "O'Brien 旧目录 [v1.6]", "Neos75Screen");
  const newInstall = path.join(tmp, "New Install Dir", "Neos75Screen");
  const homeDir = path.join(tmp, "home");
  const outsideDir = path.join(tmp, "outside_secret");
  const prevCustom = path.join(prevInstall, "resources", "design", "custom");
  const newInstCustom = path.join(newInstall, "resources", "design", "custom");
  const dstCustom = path.join(homeDir, "design", "custom");
  const junctionInPrev = path.join(prevCustom, "secret_link");

  try {
    // 1. Fresh install with ONLY stock README.md must not create destination custom dir
    fs.mkdirSync(newInstCustom, { recursive: true });
    fs.writeFileSync(path.join(newInstCustom, "README.md"), "stock", "utf8");
    execFileSync(WIN_POWERSHELL, ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", migrateCmd], {
      env: {
        ...process.env,
        NEOS75_HOME: homeDir,
        NEOS75_NSIS_INSTDIR: newInstall,
        NEOS75_NSIS_PREVDIR: "",
        NEOS75_NSIS_UNINSTKEY: "",
      },
    });
    assert.equal(fs.existsSync(dstCustom), false);

    // 2. Upgrade from legacy v1.6.1 install dir (even while switching to a new install dir)
    fs.mkdirSync(path.join(prevCustom, "assets"), { recursive: true });
    fs.mkdirSync(dstCustom, { recursive: true });
    fs.mkdirSync(outsideDir, { recursive: true });
    fs.writeFileSync(path.join(prevCustom, "README.md"), "old stock readme", "utf8");
    fs.writeFileSync(path.join(prevCustom, "my_dashboard.html"), "<html>v1 user page</html>", "utf8");
    fs.writeFileSync(path.join(prevCustom, "assets", "icon.svg"), "<svg/>", "utf8");
    fs.writeFileSync(path.join(prevCustom, "assets", "README.md"), "nested user note", "utf8");
    fs.writeFileSync(path.join(prevCustom, "already_migrated.html"), "OLD STALE", "utf8");
    fs.writeFileSync(path.join(dstCustom, "already_migrated.html"), "NEW EDITED", "utf8");
    fs.writeFileSync(path.join(outsideDir, "secret.txt"), "do not follow junction", "utf8");
    fs.symlinkSync(outsideDir, junctionInPrev, "junction");

    execFileSync(WIN_POWERSHELL, ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", migrateCmd], {
      env: {
        ...process.env,
        NEOS75_HOME: homeDir,
        NEOS75_NSIS_INSTDIR: newInstall,
        NEOS75_NSIS_PREVDIR: prevInstall,
        NEOS75_NSIS_UNINSTKEY: "",
      },
    });

    // Simulate uninstallOldVersion wiping the entire old installation directory
    fs.unlinkSync(junctionInPrev);
    fs.rmSync(prevInstall, { recursive: true, force: true });

    assert.equal(fs.readFileSync(path.join(dstCustom, "my_dashboard.html"), "utf8"), "<html>v1 user page</html>");
    assert.equal(fs.readFileSync(path.join(dstCustom, "assets", "icon.svg"), "utf8"), "<svg/>");
    assert.equal(fs.readFileSync(path.join(dstCustom, "assets", "README.md"), "utf8"), "nested user note");
    assert.equal(fs.readFileSync(path.join(dstCustom, "already_migrated.html"), "utf8"), "NEW EDITED");
    assert.equal(fs.existsSync(path.join(dstCustom, "README.md")), false);
    assert.equal(fs.existsSync(path.join(dstCustom, "secret_link")), false);

    // 3. flashing.lock guard respects NEOS75_HOME and returns 42 when locked by a live PID
    const lockFile = path.join(homeDir, "flashing.lock");
    fs.writeFileSync(lockFile, JSON.stringify({ pid: process.pid }), "utf8");
    assert.throws(
      () => execFileSync(WIN_POWERSHELL, ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", lockCmd], {
        env: { ...process.env, NEOS75_HOME: homeDir },
      }),
      err => err && err.status === 42,
    );
    fs.unlinkSync(lockFile);
    execFileSync(WIN_POWERSHELL, ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", lockCmd], {
      env: { ...process.env, NEOS75_HOME: homeDir },
    });
  } finally {
    try { fs.unlinkSync(junctionInPrev); } catch { /* ignore */ }
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
});
