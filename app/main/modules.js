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
  return { envelope, stem, tag: release.tag_name };
}

async function stageRelease({ store, plan, version, fetcher, assetUrl, signal, progress }) {
  return store.prepare(plan.envelope, version, async (required, downloads) => {
    const total = required.reduce((n, [, spec]) => n + spec.size, 0);
    let transferred = 0;
    const start = Date.now();
    let last = 0;
    for (const [name, spec] of required) {
      const url = assetUrl(plan.tag, plan.stem + "-" + name + ".n75");
      const out = await fs.promises.open(path.join(downloads, name + ".n75"), "wx");
      const hash = createHash("sha256");
      try {
        const size = await receive(fetcher, url, spec.size,
          AbortSignal.any([signal, AbortSignal.timeout(300000)]), async chunk => {
            hash.update(chunk);
            await out.writeFile(chunk);
            transferred += chunk.length;
            const now = Date.now();
            if (now - last > 120 || transferred === total) {
              last = now;
              progress({ total, transferred, percent: Math.min(99, transferred * 100 / total),
                bytesPerSecond: transferred * 1000 / Math.max(1, now - start) });
            }
          });
        if (size !== spec.size || hash.digest("hex") !== spec.sha256) throw new Error("更新模块校验失败，请重试");
      } finally {
        await out.close();
      }
    }
    progress({ message: "正在校验新版文件…", bytesPerSecond: 0 });
  }, signal);
}

module.exports = { inspectRelease, stageRelease };
