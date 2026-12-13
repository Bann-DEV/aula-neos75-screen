"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { loadMain } = require("./main-harness");

test("only the main frame can request the fixed official manual URL", async t => {
  const opened = [];
  const { handlers, context, fakeWin, tempRoot } = loadMain({
    electronOverrides: { shell: { openExternal: async url => opened.push(url) } },
  });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));
  vm.runInContext("win = __fakeWin", Object.assign(context, { __fakeWin: fakeWin }));
  const open = handlers.get("open-manual");
  assert.equal(await open({ senderFrame: {} }), false);
  assert.equal(await open({ senderFrame: fakeWin.webContents.mainFrame }, "https://example.org"), true);
  assert.equal(opened.length, 1);
  assert.match(opened[0], /^https:\/\/cdn2\.aulacn\.com\/storage\/\d+\/\w+\.pdf$/);
});
