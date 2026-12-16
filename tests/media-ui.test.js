"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");

function loadMainImportHandler(customDir) {
  const src = fs.readFileSync(path.join(ROOT, "app", "main.js"), "utf8");
  const handlers = new Map();
  const mainFrame = { id: 1 };
  const fakeWin = {
    isDestroyed: () => false,
    webContents: { mainFrame, send() {} },
  };
  const openedUrls = [];
  const electron = {
    app: {
      isPackaged: false,
      getVersion: () => "1.7.0",
      getPath: k => (k === "appData" || k === "temp" ? customDir : customDir),
      setPath() {},
      requestSingleInstanceLock: () => false,
      quit() {},
      exit() {},
      on() {},
      whenReady: () => new Promise(() => {}),
      getLoginItemSettings: () => ({ openAtLogin: false }),
      setLoginItemSettings() {},
    },
    BrowserWindow: class {},
    ipcMain: { handle: (ch, fn) => handlers.set(ch, fn) },
    dialog: { showOpenDialog: async () => ({ canceled: true, filePaths: [] }), showErrorBox() {}, showMessageBox() {} },
    Menu: { buildFromTemplate: () => ({}) },
    Tray: class {},
    nativeImage: { createFromPath: () => ({}) },
    nativeTheme: { shouldUseDarkColors: true, on() {} },
    shell: {
      showItemInFolder() {},
      openPath: async () => "",
      openExternal: async u => { openedUrls.push(u); return true; },
    },
    clipboard: { writeText() {} },
  };
  const mod = { exports: {} };
  const sandbox = {
    require: id => {
      if (id === "electron") return electron;
      if (id.startsWith("./")) return require(path.join(ROOT, "app", id));
      return require(id);
    },
    module: mod,
    exports: mod.exports,
    __filename: path.join(ROOT, "app", "main.js"),
    __dirname: path.join(ROOT, "app"),
    process: { ...process, argv: ["electron", "."], env: { ...process.env, NEOS75_CUSTOM: customDir } },
    console, Buffer, setTimeout, clearTimeout, setInterval, clearInterval, URL,
  };
  vm.runInNewContext(src, sandbox, { filename: path.join(ROOT, "app", "main.js") });
  // Attach fake main window so isMainWindowFrame passes for our synthetic mainFrame.
  vm.runInNewContext("win = __fakeWin;", Object.assign(sandbox, { __fakeWin: fakeWin }));
  return { handlers, mainFrame, openedUrls };
}

test("Page 5 modal uses native <dialog> with modern-web-guidance rules and generalized media picker", () => {
  const html = fs.readFileSync(path.join(ROOT, "app", "renderer", "index.html"), "utf8");
  const css = fs.readFileSync(path.join(ROOT, "app", "renderer", "styles.css"), "utf8");
  const appJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "app.js"), "utf8");
  const mainJs = fs.readFileSync(path.join(ROOT, "app", "main.js"), "utf8");
  const preloadJs = fs.readFileSync(path.join(ROOT, "app", "preload.js"), "utf8");

  // Native <dialog> contract: no redundant role="dialog" or aria-modal, has closedby + aria-labelledby + h1 + safe autofocus.
  const dlgMatch = html.match(/<dialog\b[^>]*id="page5-dialog"[^>]*>([\s\S]*?)<\/dialog>/);
  assert.ok(dlgMatch, "page5-dialog must exist as a native <dialog>");
  const dlgTag = dlgMatch[0].slice(0, dlgMatch[0].indexOf(">") + 1);
  assert.match(dlgTag, /closedby="any"/);
  assert.match(dlgTag, /aria-labelledby="p5-title"/);
  assert.doesNotMatch(dlgTag, /role="dialog"|aria-modal/);
  assert.match(dlgMatch[1], /<h1\s+id="p5-title">/);
  assert.match(dlgMatch[1], /id="p5-cancel"[^>]*autofocus/);
  assert.match(html, /id="d-save-page5"/);

  // CSS rules: overscroll containment on dialog:modal & dialog::backdrop, display scoped to [open], sticky drawer footer, filename end-visible truncation.
  assert.match(css, /dialog:modal\s*\{[^}]*overscroll-behavior:\s*contain/);
  assert.match(css, /dialog::backdrop\s*\{[^}]*overflow:\s*hidden[^}]*overscroll-behavior:\s*contain/);
  assert.match(css, /dialog\.p5-dialog\[open\]\s*\{[^}]*display:\s*flex/);
  assert.match(css, /\.drawer-actions\s*\{[^}]*position:\s*sticky/);
  assert.match(css, /\.filename\s*\{[^}]*display:\s*flex[^}]*white-space:\s*nowrap/);
  assert.match(css, /\.filename\s*>\s*span\s*\{[^}]*overflow:\s*hidden[^}]*text-overflow:\s*ellipsis/);

  // Consumer-grade media-first UX contracts: quick add media button, HTML import button, file drop, deduplicated neos_photo card, webUtils.getPathForFile.
  assert.match(html, /id="btn-add-media"/);
  assert.match(html, /id="btn-import-html"/);
  assert.match(html, /id="d-dest-hint"/);
  assert.match(appJs, /dlg\.showModal\(\)/);
  assert.match(appJs, /dlg\.returnValue\s*=\s*""/);
  assert.match(appJs, /closedBy["']\s+in\s+HTMLDialogElement\.prototype/);
  assert.match(appJs, /case\s+"media_upload":/);
  assert.match(appJs, /\/api\/screen\/page5/);
  assert.match(appJs, /function isMediaWidget\(/);
  assert.match(appJs, /function handleDroppedFilesOnCycle\(/);
  assert.match(appJs, /function renderFilename\(/);
  assert.match(appJs, /hasUnifiedMedia && w\.name === "neos_photo"/);
  assert.match(mainJs, /ipcMain\.handle\("pick-media"/);
  assert.match(mainJs, /ipcMain\.handle\("import-html"/);
  assert.match(preloadJs, /pickMedia:\s*\(\)\s*=>\s*ipcRenderer\.invoke\("pick-media"\)/);
  assert.match(preloadJs, /importHtml:\s*filePath\s*=>\s*ipcRenderer\.invoke\("import-html",\s*filePath\)/);
  assert.match(preloadJs, /getPathForFile:.*webUtils\.getPathForFile/);
});

test("neos_media built-in page declares unified picture/animation/video title and dynamic playback", () => {
  const mediaHtml = fs.readFileSync(path.join(ROOT, "design", "neos", "neos_media.html"), "utf8");
  const photoHtml = fs.readFileSync(path.join(ROOT, "design", "neos", "neos_photo.html"), "utf8");
  assert.match(mediaHtml, /<body\b[^>]*data-media-editor="media"/);
  assert.match(photoHtml, /<body\b[^>]*data-media-editor="image"/);
  assert.match(mediaHtml, /name="neos75:title"\s+content="图片 \/ 动图 \/ 视频"/);
  for (const ext of ["gif", "webp", "apng", "mp4", "webm", "mov", "jpg", "png"]) {
    assert.ok(mediaHtml.includes(`"${ext}"`), `neos_media.html should accept ${ext}`);
  }
  assert.match(mediaHtml, /document\.createElement\("video"\)/);
  assert.match(mediaHtml, /video\.playbackRate\s*=\s*speed/);
});

test("import-html IPC copies HTML safely into customDir, avoids clobbering, and rejects non-HTML", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-import-html-"));
  const customDir = path.join(root, "custom");
  const srcDir = path.join(root, "downloads");
  fs.mkdirSync(srcDir, { recursive: true });
  try {
    const { handlers, mainFrame } = loadMainImportHandler(customDir);
    const importHtml = handlers.get("import-html");
    assert.ok(importHtml);

    // Reject non-HTML extension.
    const txtFile = path.join(srcDir, "notes.txt");
    fs.writeFileSync(txtFile, "hello", "utf8");
    const bad = await importHtml({ senderFrame: mainFrame }, txtFile);
    assert.equal(bad.ok, false);

    // Import valid HTML.
    const htmlFile = path.join(srcDir, "my cool page.html");
    fs.writeFileSync(htmlFile, "<!doctype html><html><body>ok</body></html>", "utf8");
    const first = await importHtml({ senderFrame: mainFrame }, htmlFile);
    assert.equal(first.ok, true);
    assert.equal(first.name, "my_cool_page");
    assert.equal(first.alreadyPresent, false);
    assert.ok(fs.existsSync(first.path));

    // Importing a second copy with the same name auto-suffixes _2 without overwriting.
    const second = await importHtml({ senderFrame: mainFrame }, htmlFile);
    assert.equal(second.ok, true);
    assert.equal(second.name, "my_cool_page_2");
    assert.ok(fs.existsSync(second.path));

    // Re-importing a file already inside customDir is a no-op.
    const existing = await importHtml({ senderFrame: mainFrame }, first.path);
    assert.equal(existing.ok, true);
    assert.equal(existing.name, "my_cool_page");
    assert.equal(existing.alreadyPresent, true);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("open-external-url IPC strictly allows main-frame HTTPS URLs and renderer exposes drawer/settings credits", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "neos75-ext-url-"));
  try {
    const { handlers, mainFrame, openedUrls } = loadMainImportHandler(root);
    const openExternal = handlers.get("open-external-url");
    assert.ok(openExternal);

    // Reject non-main-frame and unsafe protocols/credentials.
    assert.equal(await openExternal({ senderFrame: { id: 999 } }, "https://example.com"), false);
    for (const bad of [
      "",
      "http://example.com",
      "file:///etc/passwd",
      "javascript:alert(1)",
      "https://user:pass@example.com/a",
      "https://example.com/has space",
      "not a url",
    ]) {
      assert.equal(await openExternal({ senderFrame: mainFrame }, bad), false, `should reject ${bad}`);
    }
    assert.equal(openedUrls.length, 0);

    // Allow clean HTTPS URL from main frame.
    assert.equal(
      await openExternal({ senderFrame: mainFrame }, "https://codepen.io/tomhazledine/pen/RwxeVw"),
      true,
    );
    assert.deepEqual(openedUrls, ["https://codepen.io/tomhazledine/pen/RwxeVw"]);

    // Verify drawer and settings credits markup/wiring.
    const html = fs.readFileSync(path.join(ROOT, "app", "renderer", "index.html"), "utf8");
    const appJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "app.js"), "utf8");
    assert.match(html, /<ul\s+class="d-credits hidden"\s+id="d-credits"/);
    assert.match(html, /<details\s+class="settings-advanced credits-fold"\s+id="s-credits">/);
    assert.match(html, /设计师 MSH/);
    assert.match(html, /社区用户 coolmanman/);
    assert.match(html, /Tom Hazledine《CSS Cassette》/);
    assert.match(appJs, /function renderDrawerCredits\(/);
    assert.match(appJs, /function sanitizeCreditUrl\(/);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("Page 5 modal adapts crop aspect ratio and copy for 480x360 new firmware and 320x320 legacy firmware", () => {
  const html = fs.readFileSync(path.join(ROOT, "app", "renderer", "index.html"), "utf8");
  const css = fs.readFileSync(path.join(ROOT, "app", "renderer", "styles.css"), "utf8");
  const appJs = fs.readFileSync(path.join(ROOT, "app", "renderer", "app.js"), "utf8");

  assert.match(html, /id="p5-desc"/);
  assert.match(html, /id="p5-bezel"/);
  assert.match(html, /id="p5-mirror"/);
  assert.match(html, /id="p5-fit-cover"/);
  assert.match(css, /\.p5-bezel\.wide\s*\{\s*width:\s*204px;\s*\}/);
  assert.match(css, /\.p5-mirror\s*\{[^}]*aspect-ratio:\s*4\s*\/\s*3/);

  const start = appJs.indexOf("function page5Size()");
  const end = appJs.indexOf("function ensureDrawerCrop()");
  assert.ok(start > 0 && end > start, "page5Size and syncPage5Layout must exist in app.js");
  const snippet = appJs.slice(start, end);

  const makeEl = (extra = {}) => {
    const classes = new Set();
    return {
      style: {},
      textContent: "",
      value: "cover",
      classList: {
        toggle: (cls, force) => (force ? classes.add(cls) : classes.delete(cls)),
        contains: cls => classes.has(cls),
      },
      ...extra,
    };
  };

  const els = {
    "#p5-bezel": makeEl(),
    "#p5-mirror": makeEl(),
    "#p5-desc": makeEl(),
    "#p5-fit-cover": makeEl(),
    "#p5-crop-hint": makeEl(),
    "#p5-fit": makeEl({ value: "cover" }),
  };
  const S = { status: { device: {} } };
  const ctx = { S, $: sel => els[sel] || null };
  vm.runInNewContext(`${snippet}; this.page5Size = page5Size; this.syncPage5Layout = syncPage5Layout;`, ctx);

  const sz = () => ({ ...ctx.page5Size() });

  // 1. Live A5 41 14 query: 480x360 full-screen firmware.
  S.status = { device: { page5: { width: 480, height: 360 } } };
  assert.deepEqual(sz(), { width: 480, height: 360, detected: true });
  ctx.syncPage5Layout();
  assert.equal(els["#p5-bezel"].classList.contains("wide"), true);
  assert.equal(els["#p5-mirror"].style.aspectRatio, "480 / 360");
  assert.match(els["#p5-desc"].textContent, /480×360 全屏/);
  assert.equal(els["#p5-fit-cover"].textContent, "填满裁切（480×360）");
  assert.match(els["#p5-crop-hint"].textContent, /^480×360：拖动/);

  // 2. Live A5 41 14 query: legacy 320x320 square firmware.
  S.status = { device: { page5: { width: 320, height: 320 } } };
  assert.deepEqual(sz(), { width: 320, height: 320, detected: true });
  ctx.syncPage5Layout();
  assert.equal(els["#p5-bezel"].classList.contains("wide"), false);
  assert.equal(els["#p5-mirror"].style.aspectRatio, "320 / 320");
  assert.match(els["#p5-desc"].textContent, /320×320/);
  assert.doesNotMatch(els["#p5-desc"].textContent, /全屏/);
  assert.equal(els["#p5-fit-cover"].textContent, "填满裁切（320×320）");
  assert.match(els["#p5-crop-hint"].textContent, /^320×320：拖动/);

  // 3. Contain mode preserves its own hint text on layout sync.
  els["#p5-fit"].value = "contain";
  els["#p5-crop-hint"].textContent = "完整显示不裁切，拖动缩放滑块可切换裁切";
  S.status = { device: { page5: { width: 480, height: 360 } } };
  ctx.syncPage5Layout();
  assert.equal(els["#p5-crop-hint"].textContent, "完整显示不裁切，拖动缩放滑块可切换裁切");

  // 4. Build-string fallback & disconnected default.
  S.status = { device: { build: "V1.0.3 Sep  6 2026 23:18:17" } };
  assert.deepEqual(sz(), { width: 320, height: 320, detected: true });
  S.status = { device: { build: "V1.0.3 Nov 11 2026 00:21:02" } };
  assert.deepEqual(sz(), { width: 480, height: 360, detected: true });
  S.status = null;
  assert.deepEqual(sz(), { width: 480, height: 360, detected: false });
});
