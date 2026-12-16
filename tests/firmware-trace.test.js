"use strict";

const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const test = require("node:test");
const { createFlasher } = require("../app/main/flasher");
const { createFirmwareHistory, firmwareReport, firmwareActivity } = require("../app/main/firmware-trace");

function client(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "neos-trace-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const jobs = [];
  const flasher = createFlasher({
    fs, path, processObj: { platform: "win32", env: {} }, ROOT: path.resolve(__dirname, ".."),
    PACKAGED: false, WINDOWS: true, MAC: false, FAKE: false, SHOTS: null, dataDir: () => dir,
    pythonPath: () => "python", getWindow: () => null, onPowerProtection() {},
    spawn(py, args) {
      const proc = Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter() });
      jobs.push({ proc, args, event: row => proc.stdout.emit("data", Buffer.from(JSON.stringify(row) + "\n")) });
      return proc;
    },
  });
  return { dir, jobs, flasher };
}

test("verify has no write options, can be cancelled and requires screen confirmation", t => {
  const { jobs, flasher } = client(t);
  for (const extra of [{ force: true }, { expectDfu: true }, { targetVersion: 5 }, { backupDir: "x" }]) {
    assert.equal(flasher.startFirmwareJob({ mode: "verify", ...extra }).ok, false);
  }
  assert.equal(jobs.length, 0);
  assert.equal(flasher.startFirmwareJob({ mode: "verify" }).ok, true);
  const { args, event, proc } = jobs[0];
  assert.deepEqual(args.slice(2), ["--gui-json", "--verify-display"]);
  assert.equal(flasher.flasherState.total, 4);
  for (const phase of ["reconnect", "boot", "trial", "display"]) {
    event({ type: "progress", phase });
    assert.equal(flasher.flasherState.writing, false);
  }
  event({ type: "done", mode: "verify", display_verified: false });
  proc.emit("close", 0);
  assert.equal(flasher.flasherState.lastResult.code, "RESULT_MISMATCH");
});

test("V5 is selected explicitly and does not persist into a V6 upgrade", t => {
  const { jobs, flasher } = client(t);
  for (const targetVersion of [1, 2, 3.5, 7, "5", "dual", null]) {
    assert.equal(flasher.startFirmwareJob({ mode: "patch", targetVersion }).ok, false);
  }
  assert.equal(flasher.startFirmwareJob({ mode: "restore", targetVersion: 5 }).ok, false);
  assert.equal(flasher.startFirmwareJob({ mode: "patch", targetVersion: 5, expectDfu: true }).ok, true);
  assert.equal(flasher.flasherState.targetVersion, 5);
  assert.deepEqual(jobs[0].args.slice(2), ["--gui-json", "--release-version", "5", "--expect-dfu"]);
  jobs[0].event({ type: "done", mode: "patch", info: { patch_version: 6 } });
  jobs[0].proc.emit("close", 0);
  assert.equal(flasher.flasherState.lastResult.code, "RESULT_MISMATCH");
  assert.equal(flasher.startFirmwareJob({ mode: "patch" }).ok, true);
  assert.equal(flasher.flasherState.targetVersion, 6);
  assert.deepEqual(jobs[1].args.slice(2), ["--gui-json"]);
  jobs[1].proc.emit("close", 1);
});

for (const [version, flags, flags2] of [[3, 127, 0], [4, 127, 0], [5, 255, 0x3f], [6, 255, 0x43f]]) {
  test(`manual V${version} matches version and both flags before and after a write`, t => {
    const { jobs, flasher } = client(t);
    const info = { patch_version: version, flags, flags2 };
    const invalid = [
      { ...info, patch_version: version === 3 ? 4 : 3 },
      { ...info, flags: flags ^ 128 },
      { ...info, flags2: flags2 ^ 0x400 },
      { ...info, flags2: undefined },
    ];
    for (const [i, result] of [...invalid, info].entries()) {
      const expectDfu = i % 2 === 0;
      assert.ok(flasher.startFirmwareJob({ mode: "patch", targetVersion: version, force: true, expectDfu }).ok);
      const { args, event, proc } = jobs.at(-1);
      assert.deepEqual(args.slice(2), ["--gui-json", "--release-version", String(version),
        ...(expectDfu ? ["--expect-dfu"] : []), "--force"]);
      assert.equal(flasher.flasherState.force, true);
      const writes = [];
      proc.stdin = { write: line => writes.push(JSON.parse(line)) };
      for (const details of [...invalid, info]) {
        event({ type: "prompt", id: "p1", kind: "confirm_write", details: { mode: "patch", ...details } });
        assert.equal(flasher.replyFirmwarePrompt("p1", "confirm").ok, details === info);
      }
      assert.deepEqual(writes, [{ id: "p1", action: "confirm" }]);
      event({ type: "done", mode: "patch", info: result });
      proc.emit("close", 0);
      const last = flasher.flasherState.lastResult;
      if (result === info) assert.equal(last.type, "done");
      else assert.equal(last.code, "RESULT_MISMATCH");
    }
    assert.ok(flasher.startFirmwareJob({ mode: "patch" }).ok);
    assert.equal(flasher.flasherState.force, false);
    assert.equal(flasher.flasherState.targetVersion, 6);
    assert.deepEqual(jobs.at(-1).args.slice(2), ["--gui-json"]);
    jobs.at(-1).proc.emit("close", 1);
  });
}

test("the main process refuses a mismatched V5 experiment before write confirmation", t => {
  const { jobs, flasher } = client(t);
  assert.equal(flasher.startFirmwareJob({ mode: "patch", targetVersion: 5, force: true }).ok, true);
  const { args, event, proc } = jobs[0];
  assert.deepEqual(args.slice(2), ["--gui-json", "--release-version", "5", "--force"]);
  assert.equal(flasher.flasherState.force, true);
  const writes = [];
  proc.stdin = { write: line => writes.push(JSON.parse(line)) };
  for (const [patch_version, flags2] of [[6, 0x43f], [5, 0x43f], [5, 0x3f]]) {
    event({ type: "prompt", id: "p1", kind: "confirm_write", details: { mode: "patch", patch_version, flags: 255, flags2 } });
    assert.equal(flasher.replyFirmwarePrompt("p1", "confirm").ok, flags2 === 0x3f);
  }
  assert.deepEqual(writes, [{ id: "p1", action: "confirm" }]);
  proc.emit("close", 1);
});

const baselineOptions = { mode: "restore", restoreSource: "baseline" };
const baselineTargets = [
  { name: "cloud_20260906_2047", build_string: "V1.0.3 Sep  6 2026 20:47:09",
    stock_shas: ["74f2fa47a76206526ade19dc66c398fa18dbfecf779c008b4470cf63706a726b"] },
  { name: "beta_20261111_0021", build_string: "V1.0.3 Nov 11 2026 00:21:02",
    stock_shas: ["04f51db018753ea54293b880d8f15790afa4c504e2d5b1bc9e4fc29c2f014cc8",
      "c9ee32bb7ba8a75d92153420c7b4108f909c2499fc09d312830bd681e8c10376"] },
];

test("baseline restore requires a matching catalog and never combines with force, backup or patch", async t => {
  const { jobs, flasher } = client(t);
  for (const extra of [{ force: true }, { backupDir: "custom" }, { backupDir: "" }, { targetVersion: 6 },
    { mode: "patch" }, { mode: "verify" }]) {
    assert.equal(flasher.startFirmwareJob({ ...baselineOptions, ...extra }).ok, false);
  }
  assert.equal(jobs.length, 0);
  for (const targets of [baselineTargets, [baselineTargets[0]], [{ ...baselineTargets[0],
    stock_shas: ["a".repeat(64)] }, baselineTargets[1]]]) {
    const probe = flasher.probeFirmwareStatus();
    const { proc, event } = jobs.at(-1);
    event({ supports_baseline_restore: true, baseline_targets: targets });
    proc.emit("close", 0);
    assert.equal((await probe).supports_baseline_restore, targets === baselineTargets);
  }
});

test("baseline restore pins the exact App before confirmation and after boot, including both November images", async t => {
  const { jobs, flasher } = client(t);
  for (const { name: target, build_string, stock_shas } of baselineTargets) {
    for (const stock_sha256 of stock_shas) {
      const details = { mode: "restore", restore_source: "baseline", target, build_string, stock_sha256,
        backup_dir: null, snapshot_dir: "pre" };
      const info = { model: "ZG06_2.31_V2.0", build: build_string, realtime: false };
      const done = { ...details, type: "done", baseline_verified: true, info };
      const wrong = [{ restore_source: "backup" }, { target: "factory_20260906_2318" },
        { build_string: "different" }, { stock_sha256: stock_sha256.slice(0, 16) }, { stock_sha256: undefined },
        { stock_sha256: baselineTargets.find(x => x.name !== target).stock_shas[0] }];
      const invalid = [...wrong, { baseline_verified: false }, { info: { ...info, model: "unknown" } },
        { info: { ...info, realtime: true } }, { info: { ...info, build: "old" } }, { mode: "already_stock" },
        ...stock_shas.filter(sha => sha !== stock_sha256).map(sha => ({ stock_sha256: sha }))];
      for (const change of [...invalid, null]) {
        const expectDfu = !!change;
        assert.ok(flasher.startFirmwareJob({ ...baselineOptions, expectDfu }).ok);
        const { args, proc, event } = jobs.at(-1);
        assert.deepEqual(args.slice(2), ["--gui-json", "--restore", "--restore-source", "baseline",
          ...(expectDfu ? ["--expect-dfu"] : [])]);
        const active = await flasher.probeFirmwareStatus();
        assert.equal(active.state.restoreSource, "baseline");
        assert.deepEqual(active.baseline_targets, baselineTargets);
        const writes = [];
        proc.stdin = { write: line => writes.push(JSON.parse(line)) };
        for (const bad of [...wrong, null]) {
          event({ type: "prompt", id: "p", kind: "confirm_write", details: { ...details, ...bad } });
          assert.equal(flasher.replyFirmwarePrompt("p", "confirm").ok, !bad);
        }
        assert.deepEqual(writes, [{ id: "p", action: "confirm" }]);
        event({ ...done, ...change });
        proc.emit("close", 0);
        const result = flasher.flasherState.lastResult;
        if (change) assert.equal(result.code, "RESULT_MISMATCH");
        else assert.equal(result.type, "done");
      }
      for (const mode of ["restore", "already_stock"]) {
        assert.ok(flasher.startFirmwareJob(baselineOptions).ok);
        jobs.at(-1).event({ ...done, mode });
        jobs.at(-1).proc.emit("close", 0);
        assert.equal(flasher.flasherState.lastResult.type, mode === "already_stock" ? "done" : "error");
      }
      assert.ok(flasher.startFirmwareJob({ mode: "restore" }).ok);
      const { event, proc } = jobs.at(-1);
      proc.stdin = { write: () => assert.fail("unexpected consent") };
      event({ type: "prompt", id: "p", kind: "confirm_write", details });
      assert.equal(flasher.replyFirmwarePrompt("p", "confirm").ok, false);
      event(done);
      proc.emit("close", 0);
      assert.equal(flasher.flasherState.lastResult.code, "RESULT_MISMATCH");
    }
  }
});

test("history survives app restarts and strips private strings and malformed records", t => {
  const { dir } = client(t);
  const log = createFirmwareHistory(fs, path, () => dir);
  log.record({ type: "started", mode: "patch", targetVersion: 5, force: true });
  log.record({ type: "log", text: "private-serial" });
  log.record({ type: "checkpoint", phase: "backup_checked", build: "V1.0.3 Sep  6 2026 20:47:09",
    trial_pending: true, serial: "private-serial", token: "private-data" });
  for (let i = 0; i <= 100; i++) log.record({ type: "progress", phase: "trial", percent: i });
  log.record({ type: "error", code: "DISPLAY_UNVERIFIED", message: "private-path" });
  const trace = { seq: 1, confirmed: 0, channel: "dual", bytes: 12345,
    first_error: { seq: 1, stage: "EP0 Feature 1/5", winerror: 1167, kind: "OSError", message: "private-path" } };
  fs.writeFileSync(path.join(dir, "screen-history.jsonl"), JSON.stringify({
    at_ms: 1, event: "lost", trace, page: "private-url", token: "private-token",
  }) + "\n{torn");
  const report = firmwareReport(fs, path, dir, "1.2.3", "win32", { session_id: "a".repeat(16),
    display_trace: trace, token: "private-token", error: "private-error", page: "private-page" });
  assert.equal(report.timeline.length, 9);
  assert.equal(report.timeline[0].trace.first_error.winerror, 1167);
  assert.equal(report.timeline[1].force, true);
  assert.equal(report.timeline[2].build, "V1.0.3 Sep  6 2026 20:47:09");
  assert.equal(report.timeline.at(-1).code, "DISPLAY_UNVERIFIED");
  assert.equal(report.current.display_trace.first_error.stage, "EP0 Feature 1/5");
  assert.ok(!JSON.stringify(report).includes("private-"));
  const [job, session] = firmwareActivity(report.timeline);
  assert.equal(job.phase, "trial");
  assert.equal(job.checkpoint, "backup_checked");
  assert.equal(job.code, "DISPLAY_UNVERIFIED");
  assert.equal(job.version, 5);
  assert.equal(session.stage, "EP0 Feature 1/5");
  assert.equal(session.winerror, 1167);
  assert.ok(!fs.readFileSync(path.join(dir, "firmware-history.jsonl"), "utf8").includes("private-"));
});

test("one error per connection stays separate from a concurrent verification", t => {
  const { dir, jobs, flasher } = client(t);
  const build = "V1.0.3 Sep  6 2026 20:47:09";
  const session_id = "a".repeat(16);
  const trace = { confirmed: 0, first_error: { stage: "EP0 Feature 1/10", winerror: 31, message: "private-device" } };
  fs.writeFileSync(path.join(dir, "screen-history.jsonl"), [
    { at_ms: 1, session_id, event: "connected", version: 6, dual_active: true, dual_serialized: true, build },
    { at_ms: 2, session_id, event: "transfer_error", trace },
    { at_ms: 3, session_id, event: "lost", trace, winerror: 1167 },
  ].map(row => JSON.stringify(row)).join("\n"));
  flasher.startFirmwareJob({ mode: "verify" });
  const { event, proc } = jobs[0];
  event({ type: "step", step: 3, total: 4 });
  event({ type: "checkpoint", phase: "startup_checked", version: 5, build });
  event({ type: "step", step: 4, total: 4 });
  event({ type: "error", message: "private-path [WinError 1167] private-device", code: "DISPLAY_UNVERIFIED" });
  proc.emit("close", 1);
  const rows = firmwareActivity(firmwareReport(fs, path, dir, "1", "win32", null).timeline);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].id, flasher.flasherState.lastResult.historyId);
  assert.equal(rows[0].version, 5);
  assert.equal(rows[0].winerror, 1167);
  assert.equal(rows[1].winerror, 31);
  assert.equal(rows[1].disconnectError, 1167);
  assert.equal(rows[1].version, 6);
  assert.equal(rows[1].serialized, true);
  assert.doesNotMatch(JSON.stringify(rows), /private-|aaaaaaaaaaaaaaaa/);
});

test("each quick check has its own result even within the same screen session", () => {
  const base = { source: "service", session_id: "1111222233334444", version: 6 };
  const rows = firmwareActivity([
    { ...base, at_ms: 1, event: "connected", dual_serialized: true },
    { ...base, at_ms: 2, event: "quick_verify", state: "verified", first_ms: 213, observed_s: 10 },
    { ...base, at_ms: 3, event: "quick_verify", state: "failed", code: "FRAME_TIMEOUT" },
    { ...base, at_ms: 4, event: "lost", winerror: 1167 },
  ]);
  assert.deepEqual(rows.map(row => [row.mode, row.outcome]), [["screen", "error"], ["quick", "error"], ["quick", "verified"]]);
  assert.equal(rows[1].code, "FRAME_TIMEOUT");
  assert.equal(rows[2].first_ms, 213);
  assert.equal(rows[2].observed_s, 10);
});

test("loss before a transfer is still visible but normal closes are not incidents", () => {
  const rows = firmwareActivity([
    { source: "service", event: "lost", at_ms: 1, winerror: 1167 },
    { source: "service", event: "closed", at_ms: 2 },
  ]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].lost, true);
  assert.equal(rows[0].winerror, 1167);
});

test("history is bounded, newest first, and a final progress event cannot imply success", () => {
  const rows = firmwareActivity(Array.from({ length: 60 }, (_, i) => ({
    source: "firmware", job: i + 1, at_ms: i + 1, event: "progress", phase: "flash", percent: 100,
  })));
  assert.equal(rows.length, 50);
  assert.equal(rows[0].outcome, "unknown");
  assert.equal(rows[0].at_ms, 60);
  assert.equal(rows.at(-1).at_ms, 11);
});
