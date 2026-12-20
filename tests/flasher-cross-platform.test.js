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
      probe.child.emit("exit", 0);
      // Node can emit exit before the last stdout chunk has arrived.
      probe.child.stdout.emit("data", Buffer.from('{"dfu_present":true}'));
      probe.child.emit("close", 0);
      const result = await pending;
      assert.ok(result.supported && result.supports_backup_free_restore && result.dfu_present);
      assert.equal(result.latest_patch_version, 6);
      assert.equal(result.latest_flags, 255);
      assert.equal(result.latest_flags2, 0x43f);
      assert.equal(result.driver_mode, windows ? "winusb" : "native");
      assert.equal(flasher.openZadigTool, undefined);
      assert.equal(Boolean(probe.env.NEOS75_ZADIG), false);
      assert.equal(flasher.startFirmwareJob({ mode: "patch", expectDfu: true, force: true }).ok, false);
      for (const mode of ["patch", "restore"]) {
        const restore = mode === "restore";
        assert.ok(flasher.startFirmwareJob({ mode, restoreSource: restore ? "unpatch" : "auto", expectDfu: packaged }).ok);
        const job = spawns.at(-1);
        assert.deepEqual(job.args, ["-B", script, "--gui-json", ...(restore ? ["--restore", "--restore-source", "unpatch"] : []),
          ...(packaged ? ["--expect-dfu"] : [])]);
        assert.equal(job.py, probe.py);
        assert.equal(flasher.startFirmwareJob({ mode }).ok, false);
        if (restore) {
          for (const phase of ["flash", "boot"]) {
            job.child.stdout.emit("data", Buffer.from(JSON.stringify({ type: "progress", phase }) + "\n"));
            assert.equal(flasher.cancelFirmwareJob().ok, false);
          }
        }
        if (!restore) job.child.stdout.emit("data", Buffer.from('{"type":"done","mode":"awaiting_boot"}\n'));
        const whileClosing = await flasher.probeFirmwareStatus();
        assert.ok(whileClosing.state.active);
        assert.equal(whileClosing.state.lastResult, null);
        assert.equal(whileClosing.dfu_present, undefined);
        job.child.emit("exit", 0);
        job.child.stdout.emit("data", Buffer.from('{"type":"log","text":"service resumed"}\n'));
        job.child.emit("close", 0);
        assert.equal(flasher.flasherState.active, false);
        assert.deepEqual(flasher.flasherState.logs, ["service resumed"]);
        assert.equal(flasher.flasherState.writing, false);
        if (!restore) assert.equal(flasher.flasherState.lastResult.mode, "awaiting_boot");
        else assert.equal(flasher.flasherState.lastResult.type, "error", "exit 0 alone cannot confirm a flash");
      }
      assert.equal(flasher.startFirmwareJob({ mode: "patch", rescue: true }).ok, false);
      assert.equal(flasher.startFirmwareJob({ mode: "restore", rescue: true, force: true }).ok, false);
      assert.deepEqual(external, []);
      assert.equal(flasher.startFirmwareJob({ mode: "restore", rescue: true, restoreSource: "baseline" }).ok, false);
      assert.ok(flasher.startFirmwareJob({ mode: "restore", rescue: true }).ok);
      const rescue = spawns.at(-1);
      assert.deepEqual(rescue.args, ["-B", script, "--gui-json", "--rescue", "--restore", "--restore-source", "auto"]);
      rescue.child.stdout.emit("data", Buffer.from('{"type":"progress","phase":"driver","percent":5}\n'));
      assert.equal(flasher.cancelFirmwareJob().ok, false);
      rescue.child.stdout.emit("data", Buffer.from('{"type":"progress","phase":"driver","percent":100}\n'));
      assert.equal(flasher.flasherState.writing, false);
      rescue.child.stdout.emit("data", Buffer.from('{"type":"done","mode":"connected"}\n'));
      rescue.child.emit("close", 0);
      assert.equal(flasher.flasherState.lastResult.mode, "connected");
      assert.equal(spawns.length, 4);
    });
  }
}
