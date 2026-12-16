"use strict";

const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const path = require("node:path");
const test = require("node:test");
const { createFlasher } = require("../app/main/flasher");

for (const platform of ["darwin", "win32"]) {
  for (const packaged of [true, false]) {
    test(`${platform} ${packaged ? "packaged" : "checkout"} probe, patch and backup-free restore`, async () => {
      const windows = platform === "win32";
      const spawns = [];
      const external = [];
      const flasher = createFlasher({
        fs: { existsSync: () => true, mkdirSync() {} }, path,
        processObj: { platform, env: {} }, ROOT: "root", PACKAGED: packaged,
        WINDOWS: windows, MAC: !windows, FAKE: false, SHOTS: null,
        dataDir: () => "data", pythonPath: () => "runtime-python",
        getWindow: () => null, onPowerProtection() {},
        shell: { openExternal: url => external.push(url) },
        spawn(py, args, options) {
          const child = Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter() });
          spawns.push({ py, args, env: options.env, child });
          return child;
        },
      });
      const pending = flasher.probeFirmwareStatus();
      const probe = spawns[0];
      const script = path.join("root", ...(packaged ? ["flasher"] : []), "tools", "patch_screen.py");
      const venv = path.join("root", "firmware", ".venv", windows ? "Scripts/python.exe" : "bin/python");
      assert.equal(probe.py, packaged ? "runtime-python" : venv);
      assert.deepEqual(probe.args, ["-B", script, "--probe-json"]);
      probe.child.stdout.emit("data", Buffer.from('{"dfu_present":true}'));
      probe.child.emit("exit", 0);
      const result = await pending;
      assert.ok(result.supported && result.supports_backup_free_restore && result.dfu_present);
      assert.equal(result.latest_patch_version, 6);
      assert.equal(result.latest_flags, 255);
      assert.equal(result.latest_flags2, 0x43f);
      assert.equal(result.driver_mode, windows ? "winusb" : "native");
      assert.equal(result.zadig_needed, windows);
      assert.equal(Boolean(probe.env.NEOS75_ZADIG), windows);
      for (const mode of ["patch", "restore"]) {
        const restore = mode === "restore";
        assert.ok(flasher.startFirmwareJob({ mode, restoreSource: restore ? "unpatch" : "auto" }).ok);
        const job = spawns.at(-1);
        assert.deepEqual(job.args, ["-B", script, "--gui-json", ...(restore ? ["--restore", "--restore-source", "unpatch"] : [])]);
        assert.equal(job.py, probe.py);
        assert.equal(flasher.startFirmwareJob({ mode }).ok, false);
        job.child.emit("exit", 0);
      }
      if (!windows) assert.equal((await flasher.openZadigTool()).ok, false);
      assert.deepEqual(external, []);
      assert.equal(spawns.length, 3);
    });
  }
}
