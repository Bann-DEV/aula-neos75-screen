"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const winRetry = require(path.resolve(__dirname, "../tools/win_fs_retry.cjs"));

function fsErr(code, msg = code) {
  const e = new Error(msg);
  e.code = code;
  return e;
}

test("win_fs_retry retries transient EBUSY/EPERM/EACCES on fs.promises and succeeds", async () => {
  let writeCalls = 0;
  let renameCalls = 0;
  const retryLogs = [];
  const fakePromises = {
    async writeFile(file, data) {
      writeCalls += 1;
      if (writeCalls <= 2) throw fsErr("EBUSY", `locked ${file}`);
      return `${file}:${data}`;
    },
    async rename(src, dst) {
      renameCalls += 1;
      if (renameCalls === 1) throw fsErr("EPERM");
      return `${src}->${dst}`;
    },
    async unlink() {
      throw fsErr("ENOENT", "missing");
    },
  };

  const installed = winRetry.install({
    force: true,
    targets: { fsPromises: fakePromises },
    maxRetries: 5,
    baseDelayMs: 1,
    maxDelayMs: 5,
    sleep: async () => {},
    onRetry: (op, args, code) => retryLogs.push([op, path.win32.basename(args[0]), code]),
  });
  assert.equal(installed, true);

  assert.equal(await fakePromises.writeFile("C:\\tmp\\Neos75Screen.exe", "ok"), "C:\\tmp\\Neos75Screen.exe:ok");
  assert.equal(writeCalls, 3);
  assert.equal(await fakePromises.rename("a.exe", "b.exe"), "a.exe->b.exe");
  assert.equal(renameCalls, 2);
  assert.deepEqual(retryLogs, [
    ["writeFile", "Neos75Screen.exe", "EBUSY"],
    ["rename", "a.exe", "EPERM"],
  ]);

  // Non-transient errors fail immediately without retry
  await assert.rejects(() => fakePromises.unlink("missing.exe"), err => err.code === "ENOENT");
});

test("win_fs_retry rethrows after exhausting maxRetries and covers callback & sync fs wrappers", async () => {
  let alwaysBusy = 0;
  let cbCalls = 0;
  let syncCalls = 0;
  const fakeFs = {
    promises: {
      async writeFile() {
        alwaysBusy += 1;
        throw fsErr("EBUSY", "still locked");
      },
    },
    writeFile(file, data, cb) {
      cbCalls += 1;
      if (cbCalls === 1) return cb(fsErr("EACCES"));
      cb(null, `${file}:${data}`);
    },
    writeFileSync(file, data) {
      syncCalls += 1;
      if (syncCalls <= 2) throw fsErr("EBUSY");
      return `${file}:${data}`;
    },
  };

  winRetry.install({
    force: true,
    targets: { fs: fakeFs },
    maxRetries: 3,
    baseDelayMs: 1,
    maxDelayMs: 2,
    sleep: async () => {},
    sleepSync: () => {},
    schedule: fn => setImmediate(fn),
    onRetry: () => {},
  });

  await assert.rejects(() => fakeFs.promises.writeFile("x.exe", "1"), err => err.code === "EBUSY");
  assert.equal(alwaysBusy, 4); // initial + 3 retries

  const cbRes = await new Promise((resolve, reject) => {
    fakeFs.writeFile("y.exe", "2", (err, val) => (err ? reject(err) : resolve(val)));
  });
  assert.equal(cbRes, "y.exe:2");
  assert.equal(cbCalls, 2);

  assert.equal(fakeFs.writeFileSync("z.exe", "3"), "z.exe:3");
  assert.equal(syncCalls, 3);
});
