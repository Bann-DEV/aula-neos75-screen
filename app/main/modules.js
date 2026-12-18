"use strict";
const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");

function prefix(version, target) {
  return "Neos75Screen-" + version + "-" + target.platform + "-" + target.arch;
}

// URLs are constructed from the selected release. No URL or filesystem name comes from the manifest.
async function receive(fetcher, url, limit, signal, consume) {
  if (!url || !url.startsWith("https://")) throw new Error("无效的更新地址");
  const response = await fetcher(url, { signal, credentials: "omit", cache: "no-store" });
  return consumeBody(response, limit, consume);
}

async function consumeBody(response, limit, consume) {
  if (!response.ok || !response.body) throw new Error("HTTP " + response.status);
  let bytes = 0;
  const reader = response.body.getReader();
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) return bytes;
      bytes += value.length;
      if (bytes > limit) throw new Error("更新文件超出预期大小");
      await consume(value);
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

async function inspectRelease({ info, release, store, fetcher, assetUrl, timeout }) {
  if (!info.hasUpdate || !info.latest) return null;
  const stem = prefix(info.latest, store.target);
  const name = stem + "-modules.txt";
  const names = new Set(release.assets?.map(a => a.name));
  if (!names.has(name)) return null;
  const chunks = [];
  await receive(fetcher, assetUrl(release.tag_name, name), 32768, AbortSignal.timeout(timeout), chunk => chunks.push(chunk));
  const envelope = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  const manifest = store.validate(envelope, info.latest);
  if (!Object.keys(manifest.modules).every(key => names.has(stem + "-" + key + ".n75"))) return null;
  return { envelope, stem, tag: release.tag_name, indexed: names.has(stem + "-files.n75") };
}

// The pinned shell on 1.11.5/6 still validates every boot. Use the currently
// running signed desktop's writer for the additional file-level staging step.
function updateWriter(store, runtime, dataDir) {
  if (store.fileUpdates || !runtime?.root) return store;
  const baseRoot = process.resourcesPath;
  const target = store.target;
  return require("../shell/store").createStore({
    dir: path.join(dataDir(), "versions", target.platform + "-" + target.arch),
    target, baseRoot, running: runtime,
    python: path.join(baseRoot, "python", target.platform === "darwin" ? "bin/python3" : "python.exe"),
    publicKey: fs.readFileSync(path.join(baseRoot, "app.asar", "shell", "release.pub")),
  });
}

async function range(fetcher, url, start, end, total, signal) {
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || end <= start ||
      end > total || !url?.startsWith("https://")) throw new Error("无效的更新文件范围");
  const response = await fetcher(url, {
    signal, credentials: "omit", cache: "no-store", headers: { Range: "bytes=" + start + "-" + (end - 1) },
  });
  if (response.status !== 206) {
    await response.body?.cancel();
    // A CDN may ignore Range, or a mirror may not have the optional index yet.
    if ([200, 404, 416].includes(response.status)) return null;
    throw new Error("HTTP " + response.status);
  }
  if (response.headers.get("content-range") !== "bytes " + start + "-" + (end - 1) + "/" + total) {
    await response.body?.cancel();
    throw new Error("更新文件范围不匹配");
  }
  const chunks = [];
  const size = await consumeBody(response, end - start, chunk => chunks.push(chunk));
  if (size !== end - start) throw new Error("更新文件不完整");
  return Buffer.concat(chunks);
}

async function filePlans({ files, required, downloads, planFiles, fetcher, indexUrl, signal }) {
  if (!files || !planFiles) return {ranges: {}, indexBytes: 0};
  if (!Number.isSafeInteger(files.size) || files.size <= 0 || files.size > 256 * 1024 * 1024)
    throw new Error("无效的文件索引");
  let indexBytes = 0;
  for (const [name, spec] of required) {
    const index = files.indexes[name];
    if (!index || index.size >= spec.size || index.size > 4 * 1024 * 1024) continue;
    const data = await range(fetcher, indexUrl, index.offset, index.offset + index.size, files.size, signal);
    if (!data) break;
    if (createHash("sha256").update(data).digest("hex") !== index.sha256) throw new Error("文件索引校验失败");
    await fs.promises.writeFile(path.join(downloads, name + ".index"), data, { flag: "wx" });
    indexBytes += data.length;
  }
  if (!indexBytes) return {ranges: {}, indexBytes};
  const result = await planFiles();
  for (const [name, spec] of required) {
    const ranges = result[name];
    if (!ranges) continue;
    const size = ranges.reduce((n, [start, end]) => n + end - start, 0);
    if (size + files.indexes[name].size >= spec.size || ranges.length > 128) delete result[name];
  }
  return {ranges: result, indexBytes};
}

async function stageRelease({ store, plan, version, fetcher, assetUrl, signal, progress, runtime, dataDir }) {
  const manifest = store.validate(plan.envelope, version);
  const files = plan.indexed && manifest.files?.schema === 1 ? manifest.files : null;
  const writer = files ? updateWriter(store, runtime, dataDir) : store;
  return writer.prepare(plan.envelope, version, async (required, downloads, planFiles) => {
    const indexUrl = files ? assetUrl(plan.tag, plan.stem + "-files.n75") : null;
    const {ranges, indexBytes} = await filePlans({ files, required, downloads, planFiles, fetcher, indexUrl,
      signal: AbortSignal.any([signal, AbortSignal.timeout(60000)]) });
    const bytes = name => ranges[name].reduce((n, [a, b]) => n + b - a, 0);
    let total = required.reduce((n, [name, spec]) => n + (ranges[name] ? bytes(name) : spec.size), indexBytes);
    let transferred = indexBytes;
    const start = Date.now();
    let last = 0;
    function advance(size) {
      transferred += size;
      const now = Date.now();
      if (now - last > 120 || transferred === total) {
        last = now;
        progress({ total, transferred, percent: Math.min(99, transferred * 100 / Math.max(1, total)),
          bytesPerSecond: transferred * 1000 / Math.max(1, now - start) });
      }
    }
    for (const [name, spec] of required) {
      const url = assetUrl(plan.tag, plan.stem + "-" + name + ".n75");
      const timeout = AbortSignal.any([signal, AbortSignal.timeout(300000)]);
      if (ranges[name]) {
        const desktop = name === "desktop";
        const file = path.join(downloads, name + ".delta");
        const out = await fs.promises.open(file, "wx");
        let received = 0;
        try {
          // Bound concurrent requests. Finish each batch before closing the file or falling back.
          for (let i = 0; i < ranges[name].length; i += 4) {
            const batch = ranges[name].slice(i, i + 4);
            const buffers = await Promise.all(batch.map(([a, b]) =>
              range(fetcher, desktop ? indexUrl : url, a, b, desktop ? files.size : spec.size, timeout)));
            if (buffers.includes(null)) break;
            for (const [j, buf] of buffers.entries()) {
              let offset = 0;
              while (offset < buf.length) {
                const { bytesWritten } = await out.write(buf, offset, buf.length - offset, batch[j][0] + offset);
                if (!bytesWritten) throw new Error("无法写入更新文件");
                offset += bytesWritten;
              }
              received += buf.length;
              advance(buf.length);
            }
          }
        } finally { await out.close(); }
        if (received === bytes(name)) continue;
        await fs.promises.unlink(file);
        total += spec.size - (bytes(name) - received);
      }
      const out = await fs.promises.open(path.join(downloads, name + ".n75"), "wx");
      const hash = createHash("sha256");
      try {
        const size = await receive(fetcher, url, spec.size, timeout, async chunk => {
          hash.update(chunk);
          await out.writeFile(chunk);
          advance(chunk.length);
        });
        if (size !== spec.size || hash.digest("hex") !== spec.sha256) throw new Error("更新模块校验失败，请重试");
      } finally { await out.close(); }
    }
    progress({ message: "正在校验新版文件…", bytesPerSecond: 0 });
  }, signal);
}

module.exports = { inspectRelease, stageRelease };
