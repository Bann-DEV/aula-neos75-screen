// Official website HTML renderer for AULA Neos75 Screen (served at https://keyboard.hotaron.top/).
// Restrained hardware-grade presentation aligned with AULA Neos75's four official colorways,
// featuring the real 480x360 design/neos/*.html live pages and 1:1 CNC physical keyboard layout.

const SEMVER_RE = /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$/;

export const FAVICON_SVG = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#f4f7fb"/>
      <stop offset="45%" stop-color="#9aa2ae"/>
      <stop offset="75%" stop-color="#58a6ff"/>
      <stop offset="100%" stop-color="#f4f7fb"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="16" fill="#0d0e12"/>
  <circle cx="32" cy="32" r="20" fill="none" stroke="url(#g)" stroke-width="5.5"/>
  <circle cx="32" cy="32" r="9" fill="none" stroke="#454a56" stroke-width="1.5"/>
  <circle cx="32" cy="12" r="2.6" fill="#ffffff"/>
</svg>`;

/** @param {string} v */
export function parseSemver(v) {
  const m = String(v || "").trim().match(SEMVER_RE);
  if (!m) return null;
  return {
    nums: [BigInt(m[1]), BigInt(m[2]), BigInt(m[3])],
    pre: m[4] ? m[4].split(".") : [],
  };
}

/**
 * @param {string} a
 * @param {string} b
 * @returns {-1 | 0 | 1 | null}
 */
export function compareSemver(a, b) {
  const pa = parseSemver(a);
  const pb = parseSemver(b);
  if (!pa || !pb) return null;
  for (let i = 0; i < 3; i++) {
    if (pa.nums[i] !== pb.nums[i]) return pa.nums[i] < pb.nums[i] ? -1 : 1;
  }
  if (!pa.pre.length && !pb.pre.length) return 0;
  if (!pa.pre.length) return 1;
  if (!pb.pre.length) return -1;
  const n = Math.max(pa.pre.length, pb.pre.length);
  for (let i = 0; i < n; i++) {
    if (i >= pa.pre.length) return -1;
    if (i >= pb.pre.length) return 1;
    const ai = pa.pre[i];
    const bi = pb.pre[i];
    if (ai === bi) continue;
    const aNum = /^\d+$/.test(ai);
    const bNum = /^\d+$/.test(bi);
    if (aNum && bNum) {
      const ba = BigInt(ai);
      const bb = BigInt(bi);
      return ba < bb ? -1 : 1;
    }
    if (aNum !== bNum) return aNum ? -1 : 1;
    return ai < bi ? -1 : 1;
  }
  return 0;
}

/** @param {unknown} str */
export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** @param {number} bytes */
function formatBytesMb(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** @param {string | null | undefined} iso */
function formatDateCn(iso) {
  if (!iso || typeof iso !== "string") return "";
  const m = iso.match(/^(\d{4}-\d{2}-\d{2})/);
  return m ? m[1] : "";
}

/** @param {string} repoSlug @param {string} tag @param {string} assetName @param {string} [downloadOrigin] */
function mirrorDownloadPath(repoSlug, tag, assetName, downloadOrigin = "") {
  const prefix = downloadOrigin ? downloadOrigin.replace(/\/+$/, "") : "";
  return `${prefix}/${repoSlug}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(assetName)}`;
}

/** @param {any} rel */
function extractReleaseAssets(rel) {
  const tag = String(rel.tag_name || "").trim();
  const ver = tag.replace(/^v/i, "");
  const assets = Array.isArray(rel.assets) ? rel.assets : [];
  const winX64 = assets.find(a => a && a.name === `Neos75Screen-Setup-${ver}-x64.exe`)
    || assets.find(a => a && a.name === `Neos75Screen-Setup-${ver}.exe`)
    || assets.find(a => a && typeof a.name === "string" && a.name.toLowerCase().endsWith(".exe") && !/-arm64\.exe$/i.test(a.name))
    || null;
  const winArm64 = assets.find(a => a && a.name === `Neos75Screen-Setup-${ver}-arm64.exe`)
    || assets.find(a => a && typeof a.name === "string" && /-arm64\.exe$/i.test(a.name))
    || null;
  const macArm64 = assets.find(a => a && a.name === `Neos75Screen-${ver}-arm64.dmg`)
    || assets.find(a => a && a.name === `Neos75Screen-${ver}-arm64.zip`)
    || assets.find(a => a && typeof a.name === "string" && /-arm64\.(?:dmg|zip)$/i.test(a.name))
    || null;
  const macX64 = assets.find(a => a && a.name === `Neos75Screen-${ver}-x64.dmg`)
    || assets.find(a => a && a.name === `Neos75Screen-${ver}-x64.zip`)
    || assets.find(a => a && typeof a.name === "string" && /-x64\.(?:dmg|zip)$/i.test(a.name))
    || null;
  const macFallback = (!macArm64 && !macX64)
    ? (assets.find(a => a && typeof a.name === "string" && /\.(?:dmg|zip)$/i.test(a.name)) || null)
    : null;
  return {
    tag,
    ver,
    winX64,
    winArm64,
    macArm64: macArm64 || macFallback,
    macX64,
    winAsset: winX64 || winArm64,
    macAsset: macArm64 || macX64 || macFallback,
  };
}

/** @param {string} md @param {number} [maxLines] */
function renderSafeNotesHtml(md, maxLines = 70) {
  const raw = String(md || "").replace(/\r\n/g, "\n").trim();
  if (!raw) return '<p class="dim">暂无更新说明。</p>';
  const lines = raw.split("\n").slice(0, maxLines);
  const out = [];
  let inList = false;
  let inCode = false;
  const codeLines = [];

  const formatInline = text => escapeHtml(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");

  const closeList = () => {
    if (inList) {
      out.push("</ul>");
      inList = false;
    }
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed.startsWith("```")) {
      closeList();
      if (!inCode) {
        inCode = true;
        codeLines.length = 0;
      } else {
        out.push(`<pre class="code-block"><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
        inCode = false;
      }
      continue;
    }
    if (inCode) {
      codeLines.push(line);
      continue;
    }
    if (!trimmed) {
      closeList();
      continue;
    }
    if (trimmed.startsWith("> ")) {
      closeList();
      out.push(`<blockquote>${formatInline(trimmed.slice(2))}</blockquote>`);
      continue;
    }
    const heading = trimmed.match(/^#{1,4}\s+(.+)$/);
    if (heading) {
      closeList();
      out.push(`<h4>${formatInline(heading[1])}</h4>`);
      continue;
    }
    const bullet = trimmed.match(/^[-*•]\s+(.+)$/);
    if (bullet) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li>${formatInline(bullet[1])}</li>`);
      continue;
    }
    closeList();
    out.push(`<p>${formatInline(trimmed)}</p>`);
  }
  if (inCode && codeLines.length) {
    out.push(`<pre class="code-block"><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
  }
  closeList();
  return out.join("\n");
}

/**
 * Pick latest stable & newer prerelease per platform (Windows & macOS independently),
 * plus optional requested tag and recent history.
 * @param {any[]} list
 * @param {string | null} requestedTag
 */
function pickReleasesForPage(list, requestedTag) {
  const valid = (Array.isArray(list) ? list : []).filter(
    r => r && typeof r === "object" && !r.draft && typeof r.tag_name === "string" && parseSemver(r.tag_name),
  );
  valid.sort((a, b) => (compareSemver(b.tag_name, a.tag_name) || 0));

  let latestStable = null;
  let latestBeta = null;
  let latestWinStable = null;
  let latestMacStable = null;
  let latestWinBeta = null;
  let latestMacBeta = null;
  let highlighted = null;

  for (const rel of valid) {
    const parsed = parseSemver(rel.tag_name);
    const isPre = Boolean(rel.prerelease) || Boolean(parsed && parsed.pre.length > 0);
    const info = extractReleaseAssets(rel);
    if (requestedTag && rel.tag_name.toLowerCase() === requestedTag.toLowerCase()) {
      highlighted = rel;
    }
    if (!isPre) {
      if (!latestStable) latestStable = rel;
      if (info.winAsset && !latestWinStable) latestWinStable = rel;
      if (info.macAsset && !latestMacStable) latestMacStable = rel;
    } else {
      if (!latestBeta) latestBeta = rel;
      if (info.winAsset && !latestWinBeta) latestWinBeta = rel;
      if (info.macAsset && !latestMacBeta) latestMacBeta = rel;
    }
  }

  if (latestBeta && latestStable && (compareSemver(latestBeta.tag_name, latestStable.tag_name) || 0) <= 0) {
    latestBeta = null;
  }
  if (latestWinBeta && latestWinStable && (compareSemver(latestWinBeta.tag_name, latestWinStable.tag_name) || 0) <= 0) {
    latestWinBeta = null;
  }
  if (latestMacBeta && latestMacStable && (compareSemver(latestMacBeta.tag_name, latestMacStable.tag_name) || 0) <= 0) {
    latestMacBeta = null;
  }

  return {
    latestStable,
    latestBeta,
    latestWinStable,
    latestMacStable,
    latestWinBeta,
    latestMacBeta,
    highlighted,
    recent: valid.slice(0, 6),
  };
}

/**
 * @param {any} rel
 * @param {string} repoSlug
 * @param {{ badge: string, isPre: boolean, primary?: boolean, downloadOrigin?: string, platforms?: ("win" | "mac")[] | null, cardRole?: string, platformScope?: string }} opts
 */
function renderReleaseCard(
  rel,
  repoSlug,
  { badge, isPre, primary = false, downloadOrigin = "", platforms = null, cardRole = "", platformScope = "all" },
) {
  const { tag, ver, winX64, winArm64, macArm64, macX64 } = extractReleaseAssets(rel);
  const date = formatDateCn(rel.published_at);
  const showWin = !platforms || platforms.includes("win");
  const showMac = !platforms || platforms.includes("mac");

  const rows = [];
  if (showWin && winX64) {
    const href = mirrorDownloadPath(repoSlug, tag, winX64.name, downloadOrigin);
    const size = formatBytesMb(winX64.size);
    const label = winArm64 ? "x64 安装包" : "64 位安装包";
    rows.push(`
      <a class="dl-row" data-os="win" data-arch="x64" href="${escapeHtml(href)}" title="${escapeHtml(winX64.name)}">
        <span class="dl-info">
          <strong>Windows 10 / 11</strong>
          <span class="dim">${label}${size ? ` · ${escapeHtml(size)}` : ""}</span>
        </span>
        <span class="pill ${primary ? "primary" : ""}">下载</span>
      </a>`);
  }
  if (showWin && winArm64) {
    const href = mirrorDownloadPath(repoSlug, tag, winArm64.name, downloadOrigin);
    const size = formatBytesMb(winArm64.size);
    rows.push(`
      <a class="dl-row" data-os="win" data-arch="arm64" href="${escapeHtml(href)}" title="${escapeHtml(winArm64.name)}">
        <span class="dl-info">
          <strong>Windows 11</strong>
          <span class="dim">ARM64 安装包${size ? ` · ${escapeHtml(size)}` : ""}</span>
        </span>
        <span class="pill ${!winX64 && primary ? "primary" : ""}">下载</span>
      </a>`);
  }
  if (showMac && macArm64) {
    const href = mirrorDownloadPath(repoSlug, tag, macArm64.name, downloadOrigin);
    const size = formatBytesMb(macArm64.size);
    const macPrimary = primary && !(showWin && (winX64 || winArm64));
    rows.push(`
      <a class="dl-row" data-os="mac" data-arch="arm64" href="${escapeHtml(href)}" title="${escapeHtml(macArm64.name)}">
        <span class="dl-info">
          <strong>macOS</strong>
          <span class="dim">Apple Silicon${size ? ` · ${escapeHtml(size)}` : ""}</span>
        </span>
        <span class="pill ${macPrimary ? "primary" : ""}">下载</span>
      </a>`);
  }
  if (showMac && macX64) {
    const href = mirrorDownloadPath(repoSlug, tag, macX64.name, downloadOrigin);
    const size = formatBytesMb(macX64.size);
    const macIntelPrimary = primary && !(showWin && (winX64 || winArm64)) && !macArm64;
    rows.push(`
      <a class="dl-row" data-os="mac" data-arch="x64" href="${escapeHtml(href)}" title="${escapeHtml(macX64.name)}">
        <span class="dl-info">
          <strong>macOS</strong>
          <span class="dim">Intel (x64)${size ? ` · ${escapeHtml(size)}` : ""}</span>
        </span>
        <span class="pill ${macIntelPrimary ? "primary" : ""}">下载</span>
      </a>`);
  }
  if (!rows.length) {
    rows.push('<p class="dim" style="margin:0">该版本暂未上传安装包。</p>');
  }

  const roleAttr = cardRole ? ` data-card-role="${escapeHtml(cardRole)}"` : "";
  const platAttr = platformScope ? ` data-platform="${escapeHtml(platformScope)}"` : "";
  return `
    <article class="dl-card ${isPre ? "is-beta" : ""}"${roleAttr}${platAttr}>
      <div class="dl-head">
        <div class="dl-ver">
          <h3>v${escapeHtml(ver)}</h3>
          <span class="tag ${isPre ? "is-beta" : ""}">${escapeHtml(badge)}</span>
        </div>
        ${date ? `<span class="dim">${escapeHtml(date)}</span>` : ""}
      </div>
      <div class="dl-rows">${rows.join("")}</div>
      <details class="fold">
        <summary>查看 v${escapeHtml(ver)} 更新说明</summary>
        <div class="notes-body">${renderSafeNotesHtml(rel.body)}</div>
      </details>
    </article>`;
}

/** @param {any[]} recent @param {string} repoSlug @param {string} [downloadOrigin] */
function renderHistoryDisclosure(recent, repoSlug, downloadOrigin = "") {
  if (recent.length <= 1) return "";
  const items = recent.map(rel => {
    const { tag, ver, winX64, winArm64, macArm64, macX64 } = extractReleaseAssets(rel);
    const parsed = parseSemver(tag);
    const isPre = Boolean(rel.prerelease) || Boolean(parsed && parsed.pre.length > 0);
    const date = formatDateCn(rel.published_at);
    const links = [];
    if (winX64) {
      links.push(`<a href="${escapeHtml(mirrorDownloadPath(repoSlug, tag, winX64.name, downloadOrigin))}">${winArm64 ? "Windows x64" : "Windows"}</a>`);
    }
    if (winArm64) {
      links.push(`<a href="${escapeHtml(mirrorDownloadPath(repoSlug, tag, winArm64.name, downloadOrigin))}">Windows ARM64</a>`);
    }
    if (macArm64) {
      links.push(`<a href="${escapeHtml(mirrorDownloadPath(repoSlug, tag, macArm64.name, downloadOrigin))}">${macX64 ? "macOS ARM64" : "macOS"}</a>`);
    }
    if (macX64) {
      links.push(`<a href="${escapeHtml(mirrorDownloadPath(repoSlug, tag, macX64.name, downloadOrigin))}">macOS Intel</a>`);
    }
    return `
      <div class="hist-row">
        <span class="hist-meta">
          <strong>v${escapeHtml(ver)}</strong>
          ${isPre ? '<span class="tag is-beta">测试版</span>' : ""}
          ${date ? `<span class="dim">${escapeHtml(date)}</span>` : ""}
        </span>
        <span class="hist-links">${links.join("")}</span>
      </div>`;
  }).join("\n");

  return `
    <details class="quiet-fold">
      <summary>历史版本</summary>
      <div class="hist-list">${items}</div>
    </details>`;
}

const DEMO_PAGES = [
  { page: 7, file: "neos_hifi_player.html", short: "频谱", title: "Hi-Fi 音频频谱" },
  { page: 8, file: "neos_hifi_meters.html", short: "仪表", title: "Hi-Fi 指针仪表" },
  { page: 9, file: "neos_hifi_clock.html", short: "表盘", title: "Hi-Fi 镀铬表盘" },
  { page: 10, file: "neos_cassette.html", short: "磁带", title: "全屏磁带播放器" },
  { page: 11, file: "neos_nixie.html", short: "辉光", title: "千禧年辉光时钟" },
  { page: 12, file: "neos_clock.html", short: "时钟", title: "Néos 时钟" },
  { page: 13, file: "neos_system.html", short: "监控", title: "Néos 系统监控" },
  { page: 14, file: "neos_player.html", short: "播放", title: "Néos 正在播放" },
];

const SITE_FAQS = [
  {
    q: "支持 Windows 与 macOS 吗？需要安装原厂 Aula Hub 吗？",
    a: "完整支持 Windows 10 / 11（x64 与 ARM64）以及 macOS（Apple Silicon 与 Intel），可独立替代原厂 Aula Hub 完成改键、双旋钮、宏、高级键、RGB 灯效与 480×360 实时屏幕控制；刷写屏幕固件时需先退出 Aula Hub。",
  },
  {
    q: "自定义实时屏幕安全吗？会损耗闪存或影响原厂页面吗？",
    a: "日常实时画面仅在 RAM 内存中运行，不会反复擦写闪存，原厂 Page 1–6 完整保留；刷写前会自动只读备份并校验官方构建签名，随时可一键无损恢复原厂固件。",
  },
  {
    q: "有线、2.4G 无线和蓝牙模式分别支持哪些功能？",
    a: "USB 有线与 2.4G 接收器均支持 VIA / Vial 改键、宏、双旋钮与 RGB 灯效控制（蓝牙模式不支持 VIA）；480×360 实时屏幕推送与固件刷写需通过 USB 数据线直连。",
  },
];

/** @param {{ siteOrigin: string, repoSlug: string }} opts */
export function renderRobotsTxt({ siteOrigin, repoSlug }) {
  const base = String(siteOrigin || "https://keyboard.hotaron.top").replace(/\/+$/, "");
  return [
    "User-agent: *",
    "Allow: /",
    "Disallow: /api/",
    "Disallow: /health",
    `Disallow: /${repoSlug}/releases/download/`,
    "",
    `Sitemap: ${base}/sitemap.xml`,
    "",
  ].join("\n");
}

/** @param {{ siteOrigin: string, lastmod?: string | null }} opts */
export function renderSitemapXml({ siteOrigin, lastmod = null }) {
  const base = String(siteOrigin || "https://keyboard.hotaron.top").replace(/\/+$/, "");
  const cleanDate = formatDateCn(lastmod);
  const lastmodTag = cleanDate ? `\n    <lastmod>${escapeHtml(cleanDate)}</lastmod>` : "";
  return `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>${escapeHtml(base)}/</loc>${lastmodTag}
    <changefreq>weekly</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>
`;
}

/** @param {{ siteOrigin: string, repoSlug: string, latestVersion?: string | null, publishedDate?: string | null }} opts */
export function renderLlmsTxt({ siteOrigin, repoSlug, latestVersion = null, publishedDate = null }) {
  const base = String(siteOrigin || "https://keyboard.hotaron.top").replace(/\/+$/, "");
  const verLine = latestVersion
    ? `- Latest release: v${String(latestVersion).replace(/^v/i, "")}${publishedDate ? ` (${publishedDate})` : ""}`
    : "- Releases: available on GitHub Releases and the official download site";
  return [
    "# AULA Neos75 Screen",
    "",
    "> Open-source desktop control software (GPL-3.0-only) for the AULA Neos75 (狼蛛 Neos75) mechanical keyboard. Replaces vendor Aula Hub on Windows and macOS with live 480×360 HTML custom screen pages (RAM-only, zero daily flash wear) and 1:1 physical VIA / Vial keyboard configuration.",
    "",
    "## Key Features",
    "- Live 480×360 screen pages (Page 7–14 in the screen knob cycle): 24-band live system audio spectrum, CPU/GPU VU meters, analog clock, cassette deck, nixie tubes, image/GIF/video player, and custom HTML pages.",
    "- Complete keyboard control over USB or 2.4G receiver (no firmware change required): 1:1 keymap editor, dual-knob PC gestures, 16 macros, 4 tap-dance keys, 44 RGB effects, automatic backup, and all 4 official hardware colorways (Hades, Selene, Venus, Athena).",
    "- AI-agent ready: local HTTP/SSE API (`neos75d`), JSON CLI (`neos75ctl --json`), and built-in Skill prompt for Claude Code, Codex, and Cursor.",
    "- Safe, reversible screen firmware patching: read-only backup, build-signature verification, allow-list HID protocol guard, and one-click lossless restore to stock firmware.",
    "",
    "## Platforms & Downloads",
    "- Supported OS: Windows 10/11 (x64 & ARM64) and macOS (Apple Silicon arm64 & Intel x64).",
    verLine,
    `- Official Website & Direct Mirror: ${base}/`,
    `- GitHub Repository: https://github.com/${repoSlug}`,
    `- GitHub Releases: https://github.com/${repoSlug}/releases/latest`,
    "",
    "## Technical Documentation",
    `- README (中文): https://github.com/${repoSlug}/blob/main/README.md`,
    `- README (English): https://github.com/${repoSlug}/blob/main/README.en.md`,
    `- Screen Realtime Protocol: https://github.com/${repoSlug}/blob/main/docs/PROTOCOL.md`,
    `- Firmware Architecture: https://github.com/${repoSlug}/blob/main/docs/FIRMWARE.md`,
    `- Local Service API: https://github.com/${repoSlug}/blob/main/sdk/src/neos75screen/service/API.md`,
    "",
  ].join("\n");
}

/**
 * Render the restrained official website for AULA Neos75 Screen.
 * @param {object} params
 * @param {string} params.repoSlug
 * @param {string} params.origin
 * @param {string | null} [params.canonicalOrigin]
 * @param {any[] | null} params.releases
 * @param {string | null} [params.requestedTag]
 * @param {string | null} [params.error]
 * @param {string | null} [params.panUrl]
 * @param {string | null} [params.panCode]
 * @param {string} [params.downloadOrigin]
 * @param {boolean} [params.preferPan]
 */
export function renderOfficialSite({
  repoSlug,
  origin = "https://keyboard.hotaron.top",
  canonicalOrigin = null,
  releases,
  requestedTag = null,
  error = null,
  panUrl = null,
  panCode = null,
  downloadOrigin = "",
  preferPan = false,
}) {
  const picked = releases ? pickReleasesForPage(releases, requestedTag) : {
    latestStable: null,
    latestBeta: null,
    latestWinStable: null,
    latestMacStable: null,
    latestWinBeta: null,
    latestMacBeta: null,
    highlighted: null,
    recent: [],
  };
  const {
    latestStable,
    latestBeta,
    latestWinStable,
    latestMacStable,
    latestWinBeta,
    latestMacBeta,
    recent,
  } = picked;
  let { highlighted } = picked;
  const heroRelease = latestStable || latestBeta || null;
  const heroInfo = heroRelease ? extractReleaseAssets(heroRelease) : null;
  const heroWinRelease = latestWinStable || latestWinBeta || heroRelease;
  const heroMacRelease = latestMacStable || latestMacBeta || heroRelease;
  const heroWinInfo = heroWinRelease ? extractReleaseAssets(heroWinRelease) : null;
  const heroMacInfo = heroMacRelease ? extractReleaseAssets(heroMacRelease) : null;
  const heroVerLabel = (heroWinInfo && heroWinInfo.winAsset && heroMacInfo && heroMacInfo.macAsset && heroWinInfo.ver !== heroMacInfo.ver)
    ? `Windows v${heroWinInfo.ver} · macOS v${heroMacInfo.ver}`
    : (heroInfo ? `v${heroInfo.ver}` : "");

  const winHref = heroWinInfo && heroWinInfo.winAsset
    ? mirrorDownloadPath(repoSlug, heroWinInfo.tag, heroWinInfo.winAsset.name, downloadOrigin)
    : "#download";
  const macHref = heroMacInfo && heroMacInfo.macAsset
    ? mirrorDownloadPath(repoSlug, heroMacInfo.tag, heroMacInfo.macAsset.name, downloadOrigin)
    : "#download";
  const heroAssets = {
    "win-x64": heroWinInfo && heroWinInfo.winX64 ? {
      href: mirrorDownloadPath(repoSlug, heroWinInfo.tag, heroWinInfo.winX64.name, downloadOrigin),
      file: heroWinInfo.winX64.name,
      ver: heroWinInfo.ver,
      btn: heroWinInfo.winArm64 ? "下载 Windows 版 (x64)" : "下载 Windows 版",
    } : null,
    "win-arm64": heroWinInfo && heroWinInfo.winArm64 ? {
      href: mirrorDownloadPath(repoSlug, heroWinInfo.tag, heroWinInfo.winArm64.name, downloadOrigin),
      file: heroWinInfo.winArm64.name,
      ver: heroWinInfo.ver,
      btn: "下载 Windows 版 (ARM64)",
    } : null,
    "mac-arm64": heroMacInfo && heroMacInfo.macArm64 ? {
      href: mirrorDownloadPath(repoSlug, heroMacInfo.tag, heroMacInfo.macArm64.name, downloadOrigin),
      file: heroMacInfo.macArm64.name,
      ver: heroMacInfo.ver,
      btn: heroMacInfo.macX64 ? "下载 macOS 版 (Apple Silicon)" : "下载 macOS 版",
    } : null,
    "mac-x64": heroMacInfo && heroMacInfo.macX64 ? {
      href: mirrorDownloadPath(repoSlug, heroMacInfo.tag, heroMacInfo.macX64.name, downloadOrigin),
      file: heroMacInfo.macX64.name,
      ver: heroMacInfo.ver,
      btn: "下载 macOS 版 (Intel)",
    } : null,
  };

  let downloadCardsHtml = "";
  if (error || !releases) {
    downloadCardsHtml = `
      <article class="dl-card">
        <h3>暂时无法获取版本列表</h3>
        <p class="dim" style="margin:8px 0 18px">${escapeHtml(error || "请稍后刷新重试，或前往 GitHub Releases。")}</p>
        <div class="cta-row" style="justify-content:flex-start">
          <a class="pill primary" href="/">刷新重试</a>
          <a class="pill" href="https://github.com/${escapeHtml(repoSlug)}/releases" rel="noopener noreferrer">GitHub Releases</a>
        </div>
      </article>`;
  } else {
    /** @type {Array<{ rel: any, badge: string, isPre: boolean, platforms: ("win" | "mac")[] | null, cardRole: string, platformScope: string }>} */
    const stableEntries = [];
    if (latestWinStable && latestMacStable && latestWinStable.tag_name === latestMacStable.tag_name) {
      stableEntries.push({
        rel: latestWinStable,
        badge: "最新正式版",
        isPre: false,
        platforms: null,
        cardRole: "stable",
        platformScope: "all",
      });
    } else {
      if (latestWinStable) {
        stableEntries.push({
          rel: latestWinStable,
          badge: latestMacStable ? "Windows 最新正式版" : "最新正式版",
          isPre: false,
          platforms: ["win"],
          cardRole: "stable",
          platformScope: "win",
        });
      }
      if (latestMacStable) {
        stableEntries.push({
          rel: latestMacStable,
          badge: latestWinStable ? "macOS 最新正式版" : "最新正式版",
          isPre: false,
          platforms: ["mac"],
          cardRole: "stable",
          platformScope: "mac",
        });
      }
      stableEntries.sort((a, b) => (compareSemver(b.rel.tag_name, a.rel.tag_name) || 0));
      if (!stableEntries.length && latestStable) {
        stableEntries.push({
          rel: latestStable,
          badge: "最新正式版",
          isPre: false,
          platforms: null,
          cardRole: "stable",
          platformScope: "all",
        });
      }
    }

    /** @type {Array<{ rel: any, badge: string, isPre: boolean, platforms: ("win" | "mac")[] | null, cardRole: string, platformScope: string }>} */
    const betaEntries = [];
    if (latestWinBeta && latestMacBeta && latestWinBeta.tag_name === latestMacBeta.tag_name) {
      betaEntries.push({
        rel: latestWinBeta,
        badge: "最新测试版",
        isPre: true,
        platforms: null,
        cardRole: "beta",
        platformScope: "all",
      });
    } else {
      if (latestWinBeta) {
        betaEntries.push({
          rel: latestWinBeta,
          badge: "Windows 最新测试版",
          isPre: true,
          platforms: ["win"],
          cardRole: "beta",
          platformScope: "win",
        });
      }
      if (latestMacBeta) {
        betaEntries.push({
          rel: latestMacBeta,
          badge: "macOS 最新测试版",
          isPre: true,
          platforms: ["mac"],
          cardRole: "beta",
          platformScope: "mac",
        });
      }
      betaEntries.sort((a, b) => (compareSemver(b.rel.tag_name, a.rel.tag_name) || 0));
      if (!betaEntries.length && latestBeta && !stableEntries.length) {
        betaEntries.push({
          rel: latestBeta,
          badge: "最新测试版",
          isPre: true,
          platforms: null,
          cardRole: "beta",
          platformScope: "all",
        });
      }
    }

    const plannedCards = [...stableEntries, ...betaEntries];
    if (highlighted) {
      const hInfo = extractReleaseAssets(highlighted);
      const alreadyFullyShown = plannedCards.some(entry => {
        if (entry.rel.tag_name !== highlighted.tag_name) return false;
        if (!entry.platforms) return true;
        const needWin = Boolean(hInfo.winAsset);
        const needMac = Boolean(hInfo.macAsset);
        return (!needWin || entry.platforms.includes("win")) && (!needMac || entry.platforms.includes("mac"));
      });
      if (alreadyFullyShown) highlighted = null;
    }

    const cards = [];
    if (highlighted) {
      const parsed = parseSemver(highlighted.tag_name);
      const isPre = Boolean(highlighted.prerelease) || Boolean(parsed && parsed.pre.length > 0);
      cards.push(renderReleaseCard(highlighted, repoSlug, {
        badge: isPre ? "指定测试版" : "指定版本",
        isPre,
        primary: true,
        downloadOrigin,
        cardRole: "highlighted",
        platformScope: "all",
      }));
    }
    let hasPrimaryCard = Boolean(highlighted) || Boolean(preferPan);
    for (const entry of plannedCards) {
      const isPrimary = !hasPrimaryCard;
      if (isPrimary) hasPrimaryCard = true;
      cards.push(renderReleaseCard(entry.rel, repoSlug, {
        badge: entry.badge,
        isPre: entry.isPre,
        primary: isPrimary,
        downloadOrigin,
        platforms: entry.platforms,
        cardRole: entry.cardRole,
        platformScope: entry.platformScope,
      }));
    }
    downloadCardsHtml = cards.length
      ? cards.join("\n")
      : '<article class="dl-card"><h3>暂无可下载版本</h3></article>';
  }

  const pageTabsHtml = DEMO_PAGES.map((p, i) => `
    <button type="button" class="page-tab${i === 0 ? " active" : ""}" data-page-idx="${i}">${escapeHtml(p.short)}</button>`).join("");
  const demoCleanUrl = preferPan;
  const initialDemoSrc = demoCleanUrl
    ? "/demo/neos/neos_hifi_player/"
    : "/demo/neos/neos_hifi_player.html?page=7";

  const safePanUrl = typeof panUrl === "string" && /^https:\/\/pan\.baidu\.com\//i.test(panUrl.trim())
    ? panUrl.trim()
    : null;
  const safePanCode = typeof panCode === "string" && panCode.trim() ? panCode.trim() : "";
  const panRowHtml = safePanUrl ? `
        <a class="dl-row pan-row" href="${escapeHtml(safePanUrl)}" target="_blank" rel="noopener noreferrer">
          <span class="dl-info">
            <strong>${preferPan ? "百度网盘高速下载（Windows & macOS）" : "百度网盘备用下载"}</strong>
            <span class="dim">${safePanCode ? `提取码：${escapeHtml(safePanCode)} · ` : ""}${preferPan ? "国内免代理直接下载安装包" : "国内无法直连下载时使用"}</span>
          </span>
          <span class="pill ${preferPan ? "primary" : ""}">打开网盘 ↗</span>
        </a>` : "";
  const heroCtaHtml = preferPan && safePanUrl ? `
        <a class="pill primary lg" href="${escapeHtml(safePanUrl)}" target="_blank" rel="noopener noreferrer">百度网盘下载${safePanCode ? `（提取码 ${escapeHtml(safePanCode)}）` : ""}</a>
        <a class="pill lg" href="#download">其他下载方式</a>
        <a class="pill ghost lg" href="https://github.com/${escapeHtml(repoSlug)}" rel="noopener noreferrer">源码 ↗</a>` : `
        <a class="pill primary lg" id="hero-dl-win" href="${escapeHtml(winHref)}">下载 Windows 版</a>
        <a class="pill lg" id="hero-dl-mac" href="${escapeHtml(macHref)}">下载 macOS 版</a>
        <a class="pill ghost lg" href="https://github.com/${escapeHtml(repoSlug)}" rel="noopener noreferrer">源码 ↗</a>`;

  const cleanCanonical = String(canonicalOrigin || origin || "https://keyboard.hotaron.top").replace(/\/+$/, "");
  const canonicalUrl = `${cleanCanonical}/`;
  const ogImageUrl = `${cleanCanonical}/og-image.jpg`;
  const repoUrl = `https://github.com/${repoSlug}`;
  const pageTitle = "AULA Neos75 屏幕 · 开源桌面控制软件官网｜狼蛛 Neos75 实时小屏与 VIA 驱动";
  const pageDesc = "狼蛛 AULA Neos75 机械键盘开源桌面控制软件（Aula Hub 替代），支持 Windows 与 macOS：480×360 实时小屏（音频频谱、系统监控、时钟、GIF/视频）与 1:1 VIA/Vial 改键、双旋钮及 RGB 灯效，国内高速直连下载。";
  const pageKeywords = "AULA Neos75,狼蛛 Neos75,Neos75 屏幕,Neos75 驱动,Aula Hub 替代,AULA Neos75 macOS,Neos75 VIA,Neos75 Vial,机械键盘小屏,音频频谱,系统监控,开源键盘驱动";
  const robotsContent = error ? "noindex, nofollow" : "index, follow, max-image-preview:large";
  const heroDateIso = heroRelease && typeof heroRelease.published_at === "string" ? heroRelease.published_at : undefined;

  const jsonLd = {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "SoftwareApplication",
        name: "AULA Neos75 Screen（狼蛛 Neos75 屏幕控制软件）",
        alternateName: ["Neos75 屏幕", "AULA Neos75 驱动", "狼蛛 Neos75 驱动", "Aula Hub 开源替代"],
        description: pageDesc,
        url: canonicalUrl,
        downloadUrl: `${canonicalUrl}#download`,
        image: ogImageUrl,
        applicationCategory: "UtilitiesApplication",
        operatingSystem: "Windows 10, Windows 11, macOS",
        softwareRequirements: "AULA Neos75 mechanical keyboard (USB or 2.4G receiver)",
        ...(heroInfo ? { softwareVersion: heroInfo.ver } : {}),
        ...(heroDateIso ? { dateModified: heroDateIso, datePublished: heroDateIso } : {}),
        license: "https://www.gnu.org/licenses/gpl-3.0.html",
        isAccessibleForFree: true,
        offers: {
          "@type": "Offer",
          price: "0",
          priceCurrency: "CNY",
        },
        codeRepository: repoUrl,
        author: {
          "@type": "Person",
          name: "Tsukumi",
          url: "https://github.com/Tsukumi233",
        },
        featureList: [
          "480×360 实时自定义屏幕页面（音频频谱、系统监控、时钟、磁带、辉光管、GIF 与视频）",
          "1:1 实物键盘 VIA / Vial 改键、双旋钮手势、16 组宏、4 组高级键与 44 种 RGB 灯效",
          "支持 Windows 10/11（x64 / ARM64）与 macOS（Apple Silicon / Intel）",
          "纯 RAM 内存运行不损耗闪存，支持一键全量备份与无损恢复原厂固件",
          "内置本地 HTTP API、neos75ctl CLI 与 AI Skill 提示词扩展",
        ],
      },
      {
        "@type": "FAQPage",
        mainEntity: [
          {
            "@type": "Question",
            name: "macOS 首次打开提示「无法验证」？",
            acceptedAnswer: {
              "@type": "Answer",
              text: "开源软件未购买商业签名，将 Neos75Screen.app 拖入「应用程序」后在终端执行一次 xattr -cr /Applications/Neos75Screen.app 即可正常打开。",
            },
          },
          ...SITE_FAQS.map(item => ({
            "@type": "Question",
            name: item.q,
            acceptedAnswer: {
              "@type": "Answer",
              text: item.a,
            },
          })),
        ],
      },
    ],
  };
  const jsonLdScript = JSON.stringify(jsonLd).replace(/</g, "\\u003c");
  const faqFoldsHtml = SITE_FAQS.map(item => `
          <details class="quiet-fold">
            <summary>${escapeHtml(item.q)}</summary>
            <div class="quiet-fold-body">${escapeHtml(item.a)}</div>
          </details>`).join("");

  return `<!doctype html>
<html lang="zh-CN" data-theme="hades">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${escapeHtml(pageTitle)}</title>
  <meta name="description" content="${escapeHtml(pageDesc)}">
  <meta name="keywords" content="${escapeHtml(pageKeywords)}">
  <meta name="author" content="Tsukumi">
  <meta name="robots" content="${robotsContent}">
  <meta name="theme-color" content="#08090b">
  <link rel="canonical" href="${escapeHtml(canonicalUrl)}">
  <link rel="icon" href="/favicon.svg" type="image/svg+xml">
  <link rel="alternate" type="application/atom+xml" title="AULA Neos75 Screen Releases" href="${escapeHtml(cleanCanonical)}/${escapeHtml(repoSlug)}/releases.atom">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="AULA Neos75 Screen">
  <meta property="og:locale" content="zh_CN">
  <meta property="og:url" content="${escapeHtml(canonicalUrl)}">
  <meta property="og:title" content="${escapeHtml(pageTitle)}">
  <meta property="og:description" content="${escapeHtml(pageDesc)}">
  <meta property="og:image" content="${escapeHtml(ogImageUrl)}">
  <meta property="og:image:type" content="image/jpeg">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="狼蛛 AULA Neos75 开源桌面控制软件与 480×360 实时自定义屏幕预览">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="${escapeHtml(pageTitle)}">
  <meta name="twitter:description" content="${escapeHtml(pageDesc)}">
  <meta name="twitter:image" content="${escapeHtml(ogImageUrl)}">
  <meta name="twitter:image:alt" content="狼蛛 AULA Neos75 开源桌面控制软件与 480×360 实时自定义屏幕预览">
  <script type="application/ld+json">${jsonLdScript}</script>
  <style>
    /* Four official AULA Neos75 hardware colorways (exact tokens from app/renderer/styles.css) */
    :root, :root[data-theme="hades"] {
      color-scheme: dark;
      --bg: #08090b;
      --panel: #0e0f13;
      --card: #13151a;
      --elevated: #1b1e25;
      --inset: #0b0c10;
      --line: #1f232c;
      --hair: #3a404d;
      --hair-strong: #687082;
      --pill: #161920;
      --pill-hover: #20242e;
      --text: #e8ebf0;
      --text-strong: #ffffff;
      --dim: #939aa8;
      --faint: #676e7c;
      --accent: #2c96ff;
      --accent-soft: rgba(44, 150, 255, .14);
      --accent-border: #4da8ff;
      --accent-text: #79beff;
      --special-border: #b28d40;
      --special-text: #f1d99f;
      --chrome: linear-gradient(90deg, #5c6573 0%, #c8dcf8 40%, #58a6ff 72%, #f4f7fb 100%);
      --stage-glow: radial-gradient(60% 50% at 50% 42%, rgba(76, 154, 255, .14), transparent 72%);
      --bezel-bg: linear-gradient(160deg, #424650, #16181c 42%, #2c2f37 76%, #0f1115);
      --bezel-shadow: 0 32px 80px rgba(0, 0, 0, .72), 0 0 0 1px rgba(255, 255, 255, .08), inset 0 1px 0 rgba(255, 255, 255, .22);
      /* Physical board: Hades */
      --kb-stage-bg: radial-gradient(ellipse at 50% 0%, #161920, #0a0b0e 72%);
      --kb-chassis-top: #323439; --kb-chassis-bot: #1e2024; --kb-chassis-border: #4a4e57;
      --kb-chassis-edge: rgba(255, 255, 255, .14);
      --kb-chassis-shadow: 0 24px 56px rgba(0, 0, 0, .62), 0 2px 8px rgba(0, 0, 0, .4);
      --kb-well-bg: #111216; --kb-divider: #434750;
      --kb-plate-top: #2c2e33; --kb-plate-bot: #222428;
      --kb-alpha-top: #44464c; --kb-alpha-bot: #33353b; --kb-alpha-border: #5a5d66; --kb-alpha-lip: #1d1f23; --kb-alpha-text: #f0f2f5;
      --kb-mod-top: #34363c; --kb-mod-bot: #27292e; --kb-mod-border: #4a4d56; --kb-mod-lip: #17181c; --kb-mod-text: #d7dbe2;
      --kb-key-hover-top: #4d5360; --kb-key-hover-bot: #3a3f4a; --kb-key-hover-border: #7d889c;
      --kb-bridge-grad: linear-gradient(135deg, #626770 0%, #43474f 52%, #2b2e34 100%);
      --kb-knob-top: #50545d; --kb-knob-bot: #2b2d33; --kb-knob-slot: #191a1e; --kb-knob-ring: #7c828f;
      --kb-media-well: #15171c;
      --kb-m1-bg: radial-gradient(circle at 38% 32%, #dfe2e8, #aeb4be 68%, #838a94); --kb-m1-text: #16181d;
      --kb-m2-bg: radial-gradient(circle at 38% 32%, #9a85ff, #775ee8 65%, #553ec2); --kb-m2-text: #ffffff;
      --kb-m3-bg: radial-gradient(circle at 38% 32%, #3ca6ff, #0b84eb 65%, #0661b5); --kb-m3-text: #ffffff;
      --kb-round-bg: radial-gradient(circle at 40% 35%, #e4e7ec, #aeb3bc 68%, #7d828b); --kb-round-ring: #25282e; --kb-round-text: #16181d;
      --neos-plate-badge-bg: linear-gradient(180deg, #e5e7eb, #cfd3da); --neos-plate-badge-border: #ffffff; --neos-plate-badge-text: #22252b;
      --kb-led-well: #181a1f; --kb-led-dot: #c9d2e0; --kb-brand-ink: rgba(238, 241, 247, .76);
    }
    :root[data-theme="selene"] {
      color-scheme: dark;
      --bg: #15171b; --panel: #1c1f24; --card: #22262c; --elevated: #2c3139; --inset: #191c21;
      --line: #313740; --hair: #545d6a; --hair-strong: #8792a1;
      --pill: #2a2f37; --pill-hover: #353b45;
      --text: #eef1f5; --text-strong: #ffffff; --dim: #aeb5c0; --faint: #848c9a;
      --accent: #cfd6df; --accent-soft: rgba(207, 214, 223, .16); --accent-border: #dfe5ed; --accent-text: #e6ebf2;
      --special-border: #bfa05a; --special-text: #f3dfae;
      --chrome: linear-gradient(90deg, #747b85 0%, #f1f4f8 46%, #9ea5af 72%, #ffffff 100%);
      --stage-glow: radial-gradient(60% 50% at 50% 42%, rgba(226, 232, 240, .12), transparent 72%);
      --bezel-bg: linear-gradient(160deg, #626770, #2b2e34 42%, #444850 76%, #202328);
      --bezel-shadow: 0 30px 72px rgba(0, 0, 0, .56), 0 0 0 1px rgba(255, 255, 255, .1), inset 0 1px 0 rgba(255, 255, 255, .26);
      /* Physical board: Selene */
      --kb-stage-bg: radial-gradient(ellipse at 50% 0%, #2d323a, #1c1f24 72%);
      --kb-chassis-top: #7c7e82; --kb-chassis-bot: #5c5e63; --kb-chassis-border: #92959b;
      --kb-chassis-edge: rgba(255, 255, 255, .26);
      --kb-chassis-shadow: 0 22px 48px rgba(0, 0, 0, .48), 0 2px 6px rgba(0, 0, 0, .3);
      --kb-well-bg: #292b2f; --kb-divider: #484b50;
      --kb-plate-top: #74767a; --kb-plate-bot: #626468;
      --kb-alpha-top: #7a7c80; --kb-alpha-bot: #65676b; --kb-alpha-border: #8d9096; --kb-alpha-lip: #414348; --kb-alpha-text: #f5f6f8;
      --kb-mod-top: #606266; --kb-mod-bot: #4e5054; --kb-mod-border: #76797f; --kb-mod-lip: #36383c; --kb-mod-text: #eaedf2;
      --kb-key-hover-top: #888b91; --kb-key-hover-bot: #707379; --kb-key-hover-border: #b6bac2;
      --kb-bridge-grad: linear-gradient(135deg, #e4e7ec 0%, #b8bec6 55%, #8f959e 100%);
      --kb-knob-top: #55585e; --kb-knob-bot: #34373c; --kb-knob-slot: #1d1f23; --kb-knob-ring: #9da3ad;
      --kb-media-well: #323438;
      --kb-m1-bg: radial-gradient(circle at 38% 32%, #f1f3f6, #c6cbd2 68%, #9ba0a8); --kb-m1-text: #1c1f24;
      --kb-m2-bg: radial-gradient(circle at 38% 32%, #f1f3f6, #c6cbd2 68%, #9ba0a8); --kb-m2-text: #1c1f24;
      --kb-m3-bg: radial-gradient(circle at 38% 32%, #f1f3f6, #c6cbd2 68%, #9ba0a8); --kb-m3-text: #1c1f24;
      --kb-round-bg: radial-gradient(circle at 40% 35%, #eceff3, #bcc1c9 68%, #8f949d); --kb-round-ring: #44474e; --kb-round-text: #1c1f24;
      --neos-plate-badge-bg: linear-gradient(180deg, #686b70, #55585d); --neos-plate-badge-border: #82868c; --neos-plate-badge-text: #eceff4;
      --kb-led-well: #3f4247; --kb-led-dot: #f2f4f7; --kb-brand-ink: rgba(242, 245, 250, .82);
    }
    :root[data-theme="venus"] {
      color-scheme: light;
      --bg: #eceef2; --panel: #f4f5f8; --card: #f9fafb; --elevated: #ffffff; --inset: #ffffff;
      --line: #d5dae2; --hair: #9ca3b0; --hair-strong: #626b7a;
      --pill: #ffffff; --pill-hover: #f2f4f7;
      --text: #1c1f26; --text-strong: #101216; --dim: #555c6a; --faint: #757d8c;
      --accent: #b8495e; --accent-soft: rgba(184, 73, 94, .12); --accent-border: #b8495e; --accent-text: #9f394d;
      --special-border: #b07c20; --special-text: #855a0e;
      --chrome: linear-gradient(90deg, #c85c70 0%, #f0a4b2 48%, #b8495e 78%, #e28697 100%);
      --stage-glow: radial-gradient(60% 50% at 50% 42%, rgba(200, 92, 112, .12), transparent 72%);
      --bezel-bg: linear-gradient(160deg, #f3f4f7, #cfd3da 44%, #e5e7ec 78%, #b9bec7);
      --bezel-shadow: 0 24px 60px rgba(24, 28, 36, .16), 0 0 0 1px rgba(80, 86, 98, .22), inset 0 1px 0 rgba(255, 255, 255, .95);
      /* Physical board: Venus */
      --kb-stage-bg: radial-gradient(ellipse at 50% 0%, #e7e9ee, #d6dae2 72%);
      --kb-chassis-top: #caccd0; --kb-chassis-bot: #adb0b6; --kb-chassis-border: #9498a0;
      --kb-chassis-edge: rgba(255, 255, 255, .78);
      --kb-chassis-shadow: 0 20px 44px rgba(32, 38, 52, .18), 0 2px 6px rgba(32, 38, 52, .12);
      --kb-well-bg: #888c94; --kb-divider: #9599a2;
      --kb-plate-top: #d4d6da; --kb-plate-bot: #c1c4ca;
      --kb-alpha-top: #f7f8fa; --kb-alpha-bot: #e6e8ec; --kb-alpha-border: #c2c6ce; --kb-alpha-lip: #a5aab4; --kb-alpha-text: #1c1f26;
      --kb-mod-top: #e2e5ea; --kb-mod-bot: #cfd3da; --kb-mod-border: #b3b8c2; --kb-mod-lip: #9499a4; --kb-mod-text: #2a2f38;
      --kb-key-hover-top: #f0f1f4; --kb-key-hover-bot: #dce0e6; --kb-key-hover-border: #b8495e;
      --kb-bridge-grad: linear-gradient(135deg, #dd798b 0%, #c85c70 55%, #ab4357 100%);
      --kb-knob-top: #6d7076; --kb-knob-bot: #474a50; --kb-knob-slot: #26282c; --kb-knob-ring: #9da1a8;
      --kb-media-well: #47494f;
      --kb-m1-bg: radial-gradient(circle at 38% 32%, #e18495, #c85d71 65%, #a84457); --kb-m1-text: #ffffff;
      --kb-m2-bg: radial-gradient(circle at 38% 32%, #e18495, #c85d71 65%, #a84457); --kb-m2-text: #ffffff;
      --kb-m3-bg: radial-gradient(circle at 38% 32%, #e18495, #c85d71 65%, #a84457); --kb-m3-text: #ffffff;
      --kb-round-bg: radial-gradient(circle at 40% 35%, #f5f6f8, #d4d7dc 68%, #b6bac2); --kb-round-ring: #8b8f97; --kb-round-text: #202329;
      --neos-plate-badge-bg: linear-gradient(180deg, #f3f4f6, #e2e4e8); --neos-plate-badge-border: #b5b9c0; --neos-plate-badge-text: #2a2e35;
      --kb-led-well: #979ba3; --kb-led-dot: #ffffff; --kb-brand-ink: rgba(34, 38, 46, .72);
    }
    :root[data-theme="athena"] {
      color-scheme: light;
      --bg: #f6f6f7; --panel: #fbfbfc; --card: #ffffff; --elevated: #f5f4f0; --inset: #f7f7f8;
      --line: #e4e4e8; --hair: #a3a3ac; --hair-strong: #686872;
      --pill: #ffffff; --pill-hover: #f2f2f4;
      --text: #18181b; --text-strong: #0c0c0f; --dim: #5c5c66; --faint: #7c7c86;
      --accent: #946b18; --accent-soft: rgba(182, 138, 44, .13); --accent-border: #a67c24; --accent-text: #855e10;
      --special-border: #a87b22; --special-text: #7e590e;
      --chrome: linear-gradient(90deg, #b89442 0%, #e4c673 45%, #a27b25 75%, #d6b156 100%);
      --stage-glow: radial-gradient(60% 50% at 50% 42%, rgba(204, 160, 64, .13), transparent 72%);
      --bezel-bg: linear-gradient(160deg, #f3f2ef, #d5d4d0 45%, #e7e6e2 78%, #bfbeb9);
      --bezel-shadow: 0 24px 60px rgba(24, 24, 30, .14), 0 0 0 1px rgba(80, 78, 72, .18), inset 0 1px 0 rgba(255, 255, 255, .95);
      /* Physical board: Athena */
      --kb-stage-bg: radial-gradient(ellipse at 50% 0%, #f7f6f2, #ebe9e4 72%);
      --kb-chassis-top: #ecebe9; --kb-chassis-bot: #dad9d6; --kb-chassis-border: #c5c4c0;
      --kb-chassis-edge: rgba(255, 255, 255, .95);
      --kb-chassis-shadow: 0 20px 44px rgba(28, 26, 22, .12), 0 2px 6px rgba(28, 26, 22, .08);
      --kb-well-bg: #b8b6b0; --kb-divider: #c6c4be;
      --kb-plate-top: #f2f1ee; --kb-plate-bot: #e3e2de;
      --kb-alpha-top: #ffffff; --kb-alpha-bot: #f2f1ee; --kb-alpha-border: #d5d3cd; --kb-alpha-lip: #bbb8b0; --kb-alpha-text: #1b1b1e;
      --kb-mod-top: #efede8; --kb-mod-bot: #e1dfd9; --kb-mod-border: #c7c4bc; --kb-mod-lip: #aca9a0; --kb-mod-text: #34332f;
      --kb-key-hover-top: #fffdf7; --kb-key-hover-bot: #f5eedb; --kb-key-hover-border: #a67c24;
      --kb-bridge-grad: linear-gradient(135deg, #e4bf62 0%, #cca040 55%, #aa7f24 100%);
      --kb-knob-top: #74726d; --kb-knob-bot: #4f4e4a; --kb-knob-slot: #292825; --kb-knob-ring: #b3afa5;
      --kb-media-well: #5c5a55;
      --kb-m1-bg: radial-gradient(circle at 38% 32%, #e8c76f, #c89d3e 65%, #a27a23); --kb-m1-text: #ffffff;
      --kb-m2-bg: radial-gradient(circle at 38% 32%, #e8c76f, #c89d3e 65%, #a27a23); --kb-m2-text: #ffffff;
      --kb-m3-bg: radial-gradient(circle at 38% 32%, #e8c76f, #c89d3e 65%, #a27a23); --kb-m3-text: #ffffff;
      --kb-round-bg: radial-gradient(circle at 40% 35%, #ffffff, #e2e1dd 68%, #c7c6c1); --kb-round-ring: #9b9992; --kb-round-text: #222226;
      --neos-plate-badge-bg: linear-gradient(180deg, #ffffff, #ecebe6); --neos-plate-badge-border: #c5c2b9; --neos-plate-badge-text: #2c2a24;
      --kb-led-well: #c9c7c0; --kb-led-dot: #ffffff; --kb-brand-ink: rgba(34, 32, 26, .66);
    }

    * { box-sizing: border-box; }
    html { scroll-behavior: smooth; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font: 400 15px/1.6 MiSans, -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei UI", sans-serif;
      -webkit-font-smoothing: antialiased;
      transition: background-color .22s ease, color .22s ease;
    }
    button { font: inherit; color: inherit; }
    a { color: var(--accent-text); text-decoration: none; }
    a:hover { text-decoration: underline; }
    h1, h2, h3 { margin: 0; color: var(--text-strong); font-weight: 500; }
    .dim { color: var(--dim); }
    .wrap { max-width: 1040px; margin: 0 auto; padding: 0 24px; }

    /* Signature Neos75 pills */
    .pill {
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      height: 36px; padding: 0 18px; border-radius: 999px;
      border: 1px solid var(--hair); background: var(--pill); color: var(--text);
      font-size: 14px; font-weight: 400; white-space: nowrap; text-decoration: none;
      cursor: pointer; user-select: none; transition: border-color .16s, background .16s, transform .14s;
    }
    .pill:hover { border-color: var(--hair-strong); background: var(--pill-hover); text-decoration: none; }
    .pill.primary {
      border: 1px solid transparent;
      background: linear-gradient(var(--pill), var(--pill)) padding-box, var(--chrome) border-box;
      color: var(--text-strong); font-weight: 500;
    }
    .pill.primary:hover {
      background: linear-gradient(var(--pill-hover), var(--pill-hover)) padding-box, var(--chrome) border-box;
    }
    .pill.lg { height: 44px; padding: 0 26px; font-size: 15px; }
    .pill.ghost { background: transparent; border-color: transparent; color: var(--dim); }
    .pill.ghost:hover { color: var(--text-strong); background: var(--elevated); border-color: transparent; }

    /* Minimal translucent navigation bar */
    .nav {
      position: sticky; top: 0; z-index: 40;
      background: color-mix(in srgb, var(--bg) 82%, transparent);
      backdrop-filter: blur(18px); -webkit-backdrop-filter: blur(18px);
      border-bottom: 1px solid var(--line);
    }
    .nav-inner { height: 56px; display: flex; align-items: center; justify-content: space-between; gap: 20px; }
    .brand { display: inline-flex; align-items: center; gap: 12px; color: var(--text-strong); text-decoration: none; }
    .brand:hover { text-decoration: none; }
    .wordmark { font: 400 21px/1 Georgia, serif; letter-spacing: .06em; color: var(--text-strong); }
    .brand-sep { width: 1px; height: 16px; background: var(--hair); }
    .brand-name { font-size: 14px; color: var(--dim); letter-spacing: .06em; }
    .nav-links { display: flex; align-items: center; gap: 28px; font-size: 14px; }
    .nav-links a { color: var(--dim); transition: color .15s; }
    .nav-links a:hover { color: var(--text-strong); text-decoration: none; }

    .dots { display: inline-flex; align-items: center; gap: 8px; }
    .theme-dot {
      width: 14px; height: 14px; padding: 0; border-radius: 50%;
      border: 1.5px solid var(--hair); cursor: pointer;
      transition: transform .15s, border-color .15s, box-shadow .15s;
    }
    .theme-dot:hover { transform: scale(1.15); }
    .theme-dot.active { border-color: var(--text-strong); box-shadow: 0 0 0 2px var(--accent-soft); transform: scale(1.1); }
    .theme-dot[data-t="hades"]  { background: linear-gradient(135deg, #62666e 0%, #1a1c20 55%, #0084ea 100%); }
    .theme-dot[data-t="selene"] { background: linear-gradient(135deg, #c6cbd2 0%, #686b72 55%, #3d4046 100%); }
    .theme-dot[data-t="venus"]  { background: linear-gradient(135deg, #e5e7eb 0%, #b5b9c0 55%, #cc5f73 100%); }
    .theme-dot[data-t="athena"] { background: linear-gradient(135deg, #ffffff 0%, #e4e3e0 55%, #d0a444 100%); }

    /* Act 1: Hero + Real 480x360 Screen Centerpiece */
    .hero { padding: 80px 0 0; text-align: center; }
    .hero h1 {
      font-size: clamp(34px, 5vw, 56px); line-height: 1.12; letter-spacing: -.02em;
      font-weight: 500;
    }
    .hero-sub {
      margin: 18px auto 0; max-width: 520px;
      font-size: clamp(16px, 2vw, 19px); line-height: 1.55; font-weight: 300; color: var(--dim);
    }
    .cta-row {
      margin-top: 30px; display: flex; align-items: center; justify-content: center;
      flex-wrap: wrap; gap: 12px;
    }
    .hero-meta { margin-top: 14px; font-size: 13px; color: var(--faint); }

    .screen-stage {
      margin-top: 56px; padding: 28px 0 12px;
      background: var(--stage-glow);
      display: flex; flex-direction: column; align-items: center;
    }
    .bezel {
      width: min(100%, 584px); padding: 14px; border-radius: 22px;
      background: var(--bezel-bg); box-shadow: var(--bezel-shadow);
    }
    .mirror {
      position: relative; width: 100%; aspect-ratio: 4 / 3; border-radius: 10px;
      overflow: hidden; background: #000; box-shadow: inset 0 0 0 1px #000;
    }
    .lcd-frame {
      position: absolute; left: 0; top: 0; width: 480px; height: 360px; border: 0;
      transform-origin: 0 0; pointer-events: none; background: #000;
    }

    /* Clean gallery pager under the screen */
    .pager {
      margin-top: 28px; display: flex; align-items: center; justify-content: center;
      flex-wrap: wrap; gap: 6px;
    }
    .knob-step {
      width: 34px; height: 34px; border-radius: 50%; border: 1px solid var(--line);
      background: transparent; color: var(--dim); font-size: 16px; line-height: 1;
      display: inline-flex; align-items: center; justify-content: center;
      cursor: pointer; transition: border-color .15s, color .15s, background .15s;
    }
    .knob-step:hover { border-color: var(--hair); color: var(--text-strong); background: var(--pill); }
    .page-tabs {
      display: inline-flex; align-items: center; flex-wrap: wrap; justify-content: center; gap: 4px;
      padding: 4px; border-radius: 999px; border: 1px solid var(--line); background: var(--panel);
    }
    .page-tab {
      height: 30px; padding: 0 14px; border-radius: 999px;
      border: 1px solid transparent; background: transparent; color: var(--dim);
      font-size: 13.5px; cursor: pointer; transition: color .15s, background .15s, border-color .15s;
    }
    .page-tab:hover { color: var(--text-strong); }
    .page-tab.active {
      color: var(--text-strong); font-weight: 500;
      background: linear-gradient(var(--pill), var(--pill)) padding-box, var(--chrome) border-box;
    }
    .stage-caption { margin-top: 14px; font-size: 13.5px; color: var(--faint); }

    /* Shared section rhythm */
    .section { padding-top: 124px; }
    .section-head { text-align: center; margin-bottom: 44px; }
    .section-head h2 { font-size: clamp(26px, 3.6vw, 40px); line-height: 1.18; letter-spacing: -.015em; }
    .section-head p { margin: 12px auto 0; max-width: 520px; font-size: 16px; font-weight: 300; color: var(--dim); }

    /* Act 2: 1:1 Physical Neos75 Keyboard */
    .kb-stage {
      padding: 32px 20px; border: 1px solid var(--line); border-radius: 24px;
      background: var(--kb-stage-bg); overflow-x: auto;
    }
    .neos-chassis {
      --u: clamp(32px, 4.1vw, 46px); position: relative; width: fit-content; margin: 0 auto;
      padding: calc(var(--u) * .36) calc(var(--u) * .28) calc(var(--u) * .26);
      border-radius: calc(var(--u) * .24);
      background: linear-gradient(180deg, var(--kb-chassis-top), var(--kb-chassis-bot));
      border: 1.5px solid var(--kb-chassis-border);
      box-shadow: var(--kb-chassis-shadow), inset 0 1px 0 var(--kb-chassis-edge), inset 0 -1px 0 rgba(0, 0, 0, .18);
    }
    .neos-brand {
      position: absolute; left: calc(var(--u) * .34); top: calc(var(--u) * .07);
      font-size: calc(var(--u) * .185); font-weight: 500; letter-spacing: .24em; color: var(--kb-brand-ink);
      user-select: none; pointer-events: none; line-height: 1;
    }
    .neos-body { display: flex; align-items: stretch; gap: calc(var(--u) * .22); }
    .neos-main-well {
      position: relative; width: calc(var(--u) * 16); height: calc(var(--u) * 6);
      padding: 2px; border-radius: calc(var(--u) * .12); background: var(--kb-well-bg);
      box-shadow: inset 0 2px 5px rgba(0, 0, 0, .38); flex: none;
    }
    .neos-keys { position: relative; width: 100%; height: 100%; }
    .kb-key {
      position: absolute; display: flex; flex-direction: column; align-items: center; justify-content: center;
      padding: 2px; border-radius: calc(var(--u) * .13);
      border: 1px solid var(--kb-alpha-border);
      background: linear-gradient(180deg, var(--kb-alpha-top), var(--kb-alpha-bot));
      color: var(--kb-alpha-text);
      box-shadow: 0 2px 0 var(--kb-alpha-lip), inset 0 1px 0 rgba(255, 255, 255, .14);
      font-size: calc(var(--u) * .23); font-weight: 400; line-height: 1.05; cursor: pointer;
      overflow: hidden; text-align: center; transition: transform .08s, border-color .14s;
    }
    .kb-key.mod {
      border-color: var(--kb-mod-border);
      background: linear-gradient(180deg, var(--kb-mod-top), var(--kb-mod-bot));
      color: var(--kb-mod-text); box-shadow: 0 2px 0 var(--kb-mod-lip), inset 0 1px 0 rgba(255, 255, 255, .1);
      font-size: calc(var(--u) * .20);
    }
    .kb-key:hover { border-color: var(--kb-key-hover-border); background: linear-gradient(180deg, var(--kb-key-hover-top), var(--kb-key-hover-bot)); transform: translateY(-1px); z-index: 2; }
    .kb-key.special { border-color: var(--special-border); color: var(--special-text); }
    .kb-key.sel { border-color: var(--accent-border) !important; z-index: 3; box-shadow: 0 0 0 2px var(--accent-border), 0 0 12px var(--accent-soft), 0 2px 0 var(--kb-alpha-lip) !important; }
    .neos-right {
      position: relative; width: calc(var(--u) * 3.55); height: calc(var(--u) * 6); flex: none;
      padding: calc(var(--u) * .12) calc(var(--u) * .16); border-radius: calc(var(--u) * .12);
      border-left: 1.5px solid var(--kb-divider);
      background: linear-gradient(180deg, var(--kb-plate-top), var(--kb-plate-bot));
      box-shadow: inset 1px 0 0 rgba(255, 255, 255, .12);
      display: grid; grid-template-rows: calc(var(--u) * 1.72) calc(var(--u) * .86) calc(var(--u) * .60) 1fr;
      gap: calc(var(--u) * .10);
    }
    .neos-knob-zone { position: relative; width: 100%; height: 100%; }
    .neos-knob-bridge {
      position: absolute; left: 0; top: calc(var(--u) * .42); width: calc(var(--u) * 2.04); height: calc(var(--u) * .88);
      border-radius: 999px; transform: rotate(-40.8deg); transform-origin: center;
      background: var(--kb-bridge-grad); box-shadow: inset 0 1px 2px rgba(255, 255, 255, .32), 0 2px 5px rgba(0, 0, 0, .28);
      pointer-events: none;
    }
    .neos-knob-tag {
      position: absolute; display: inline-flex; align-items: center; justify-content: center;
      height: calc(var(--u) * .28); padding: 0 calc(var(--u) * .10); border-radius: 999px;
      background: var(--kb-well-bg); color: #eceef2; font-size: calc(var(--u) * .155); pointer-events: none; opacity: .9;
    }
    .neos-knob-tag.vol { left: calc(var(--u) * .12); top: calc(var(--u) * .04); }
    .neos-knob-tag.scr { left: calc(var(--u) * 1.12); bottom: calc(var(--u) * .02); }
    .kb-key.neos-knob {
      width: calc(var(--u) * .88); height: calc(var(--u) * .88); padding: 0; border-radius: 50%;
      border: 2px solid var(--kb-knob-ring);
      background: radial-gradient(circle at 38% 30%, var(--kb-knob-top), var(--kb-knob-bot) 74%);
      color: #f3f5f8; box-shadow: 0 3px 7px rgba(0, 0, 0, .42), inset 0 1px 1px rgba(255, 255, 255, .28);
      font-size: calc(var(--u) * .18);
    }
    .kb-key.neos-knob::before {
      content: ""; position: absolute; left: 10%; right: 10%; top: 50%; height: calc(var(--u) * .13);
      transform: translateY(-50%); border-radius: 3px; background: var(--kb-knob-slot); opacity: .72; pointer-events: none;
    }
    .kb-key.neos-knob span { position: relative; z-index: 1; text-shadow: 0 1px 2px rgba(0, 0, 0, .85); }
    .kb-key.neos-knob.vol-knob { left: calc(var(--u) * 1.02); top: calc(var(--u) * .04); }
    .kb-key.neos-knob.scr-knob { left: calc(var(--u) * .14); top: calc(var(--u) * .80); }
    .neos-leds {
      position: absolute; right: calc(var(--u) * .06); top: calc(var(--u) * .54);
      width: calc(var(--u) * .24); padding: calc(var(--u) * .09) 0; border-radius: 999px;
      background: var(--kb-led-well); display: flex; flex-direction: column; align-items: center; gap: calc(var(--u) * .10);
      pointer-events: none;
    }
    .neos-leds i { width: calc(var(--u) * .095); height: calc(var(--u) * .095); border-radius: 50%; background: var(--kb-led-dot); opacity: .88; display: block; }
    .neos-media-strip {
      display: grid; grid-template-columns: repeat(3, 1fr); gap: calc(var(--u) * .07);
      padding: calc(var(--u) * .06); border-radius: calc(var(--u) * .11); background: var(--kb-media-well);
      box-shadow: inset 0 2px 4px rgba(0, 0, 0, .45);
    }
    .kb-key.neos-media {
      position: relative; width: 100%; height: 100%; border-radius: calc(var(--u) * .09);
      padding: calc(var(--u) * .05); border: 1px solid rgba(255, 255, 255, .08); background: rgba(255, 255, 255, .04); box-shadow: none;
    }
    .kb-key.neos-media .media-disc {
      height: 100%; aspect-ratio: 1; border-radius: 50%; display: flex; align-items: center; justify-content: center;
      font-size: calc(var(--u) * .185); font-weight: 500;
      box-shadow: inset 0 1px 2px rgba(255, 255, 255, .36), 0 1px 3px rgba(0, 0, 0, .35);
    }
    .kb-key.neos-media.m1 .media-disc { background: var(--kb-m1-bg); color: var(--kb-m1-text); }
    .kb-key.neos-media.m2 .media-disc { background: var(--kb-m2-bg); color: var(--kb-m2-text); }
    .kb-key.neos-media.m3 .media-disc { background: var(--kb-m3-bg); color: var(--kb-m3-text); }
    .neos-mid-row { display: flex; align-items: center; justify-content: space-between; gap: calc(var(--u) * .16); padding: 0 calc(var(--u) * .04); }
    .kb-key.neos-round {
      position: relative; width: calc(var(--u) * .56); height: calc(var(--u) * .56); padding: 0; border-radius: 50%;
      border: 2px solid var(--kb-round-ring); background: var(--kb-round-bg); color: var(--kb-round-text);
      font-size: calc(var(--u) * .155); flex: none;
    }
    .neos-badge {
      flex: 1; height: calc(var(--u) * .54); border-radius: 999px;
      border: 1px solid var(--neos-plate-badge-border); background: var(--neos-plate-badge-bg); color: var(--neos-plate-badge-text);
      display: flex; align-items: center; justify-content: center;
      font: 500 calc(var(--u) * .185)/1 Georgia, serif; letter-spacing: .16em; user-select: none;
    }
    .neos-lcd {
      position: relative; width: 100%; height: 100%; border-radius: calc(var(--u) * .11); padding: 0;
      border: 2px solid #16181c; background: #000; overflow: hidden; cursor: pointer;
      display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px; color: #cfd6e2;
    }
    .neos-lcd:hover { border-color: var(--accent-border); }
    .neos-lcd strong { font: 400 calc(var(--u) * .22)/1 Georgia, serif; letter-spacing: .12em; color: #fff; }
    .neos-lcd span { font-size: calc(var(--u) * .15); color: #9aa1ad; }

    /* Hardware finish picker (Apple-style) */
    .finish-bar {
      margin-top: 24px; display: flex; align-items: center; justify-content: center;
      flex-wrap: wrap; gap: 10px 22px;
    }
    .finish-btn {
      display: inline-flex; align-items: center; gap: 8px; padding: 6px 12px;
      border-radius: 999px; border: 1px solid transparent; background: transparent;
      color: var(--dim); font-size: 13.5px; cursor: pointer; transition: color .15s, border-color .15s, background .15s;
    }
    .finish-btn:hover { color: var(--text-strong); }
    .finish-btn.active { color: var(--text-strong); border-color: var(--hair); background: var(--panel); }
    .finish-swatch { width: 12px; height: 12px; border-radius: 50%; border: 1px solid rgba(128, 128, 128, .45); flex: none; }
    .finish-btn[data-t="hades"]  .finish-swatch { background: linear-gradient(135deg, #62666e, #1a1c20 55%, #0084ea); }
    .finish-btn[data-t="selene"] .finish-swatch { background: linear-gradient(135deg, #c6cbd2, #686b72 55%, #3d4046); }
    .finish-btn[data-t="venus"]  .finish-swatch { background: linear-gradient(135deg, #e5e7eb, #b5b9c0 55%, #cc5f73); }
    .finish-btn[data-t="athena"] .finish-swatch { background: linear-gradient(135deg, #ffffff, #e4e3e0 55%, #d0a444); }
    .kb-hint { margin-top: 12px; text-align: center; font-size: 13.5px; color: var(--faint); min-height: 22px; }

    /* Act 3: Three Quiet Pillars (whitespace, no boxed cards) */
    .pillars {
      margin-top: 124px; padding-top: 72px; border-top: 1px solid var(--line);
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 48px;
    }
    .pillar h3 { font-size: 18px; margin-bottom: 10px; font-weight: 500; }
    .pillar p { margin: 0; font-size: 15px; line-height: 1.65; font-weight: 300; color: var(--dim); }

    /* Act 4: Clean Download Center */
    .dl-wrap { max-width: 680px; margin: 0 auto; }
    .dl-card {
      border: 1px solid var(--line); border-radius: 20px; background: var(--card);
      padding: 26px 28px;
    }
    .dl-card + .dl-card { margin-top: 16px; }
    .dl-card.is-beta { border-color: var(--hair); }
    .dl-head {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      margin-bottom: 18px;
    }
    .dl-ver { display: inline-flex; align-items: center; gap: 10px; }
    .dl-ver h3 { font-size: 22px; font-weight: 500; }
    .tag {
      display: inline-flex; align-items: center; height: 22px; padding: 0 9px; border-radius: 999px;
      font-size: 12px; border: 1px solid var(--special-border); color: var(--special-text);
    }
    .tag.is-beta { border-color: var(--accent-border); color: var(--accent-text); }
    .rec-badge {
      display: inline-flex; align-items: center; margin-left: 8px; height: 20px; padding: 0 8px;
      border-radius: 999px; font-size: 11.5px; font-weight: 400; vertical-align: 1px;
      border: 1px solid var(--accent-border); color: var(--accent-text); background: var(--accent-soft);
    }
    .dl-row.is-recommended { border-color: var(--hair); }

    .dl-rows { display: grid; gap: 10px; }
    .dl-row {
      display: flex; align-items: center; justify-content: space-between; gap: 16px;
      padding: 15px 18px; border-radius: 14px; border: 1px solid var(--line);
      background: var(--inset); color: var(--text); text-decoration: none;
      transition: border-color .15s, background .15s;
    }
    .dl-row:hover { border-color: var(--hair); background: var(--elevated); text-decoration: none; }
    .pan-row { margin: 0 0 14px; background: var(--card); border-radius: 16px; }
    .dl-card + .pan-row { margin: 14px 0 0; }
    .dl-info { display: flex; flex-direction: column; gap: 2px; }
    .dl-info strong { font-size: 15px; font-weight: 500; color: var(--text-strong); }
    .dl-info .dim { font-size: 13px; }

    .fold { margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--line); }
    .fold summary, .quiet-fold summary {
      cursor: pointer; font-size: 13.5px; color: var(--dim); user-select: none;
    }
    .fold summary:hover, .quiet-fold summary:hover { color: var(--text-strong); }

    .quiet-folds { margin-top: 18px; display: grid; gap: 10px; }
    .quiet-fold {
      border: 1px solid var(--line); border-radius: 14px; padding: 13px 18px;
      background: var(--panel);
    }
    .quiet-fold-body { margin-top: 12px; font-size: 13.5px; color: var(--dim); }
    .cmd-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-top: 8px; }
    code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px;
      color: var(--text); background: var(--inset); border: 1px solid var(--line);
      padding: 3px 8px; border-radius: 6px;
    }
    .copy-btn {
      height: 28px; padding: 0 12px; border-radius: 999px; border: 1px solid var(--hair);
      background: var(--pill); color: var(--text); font-size: 12.5px; cursor: pointer;
    }
    .copy-btn:hover { border-color: var(--hair-strong); background: var(--pill-hover); }

    .notes-body { font-size: 14px; color: var(--dim); margin-top: 12px; }
    .notes-body h4 { margin: 12px 0 6px; font-size: 14px; font-weight: 500; color: var(--text-strong); }
    .notes-body ul { margin: 6px 0 10px; padding-left: 18px; }
    .notes-body li { margin: 4px 0; }
    .notes-body p { margin: 6px 0; }
    .notes-body blockquote { margin: 8px 0; padding: 6px 12px; border-left: 2px solid var(--hair); }
    .code-block { margin: 8px 0; padding: 10px 12px; border-radius: 8px; overflow-x: auto; background: var(--inset); border: 1px solid var(--line); }
    .code-block code { background: none; border: 0; padding: 0; }

    .hist-list { margin-top: 12px; display: grid; gap: 8px; }
    .hist-row {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 8px 0; border-top: 1px solid var(--line); font-size: 13.5px;
    }
    .hist-row:first-child { border-top: 0; padding-top: 0; }
    .hist-meta, .hist-links { display: inline-flex; align-items: center; gap: 10px; flex-wrap: wrap; }

    footer {
      margin-top: 116px; border-top: 1px solid var(--line);
      padding: 30px 0 44px; font-size: 13px; color: var(--faint);
    }
    .foot { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 14px; }
    .foot-links { display: flex; align-items: center; gap: 20px; }
    .foot-links a { color: var(--dim); }
    .foot-links a:hover { color: var(--text-strong); text-decoration: none; }

    @media (max-width: 780px) {
      .nav-links { display: none; }
      .hero { padding-top: 52px; }
      .section { padding-top: 84px; }
      .pillars { margin-top: 84px; padding-top: 52px; grid-template-columns: 1fr; gap: 32px; }
      .bezel { padding: 10px; border-radius: 16px; }
      .dl-card { padding: 20px; }
    }
  </style>
</head>
<body>
  <header class="nav">
    <div class="wrap nav-inner">
      <a class="brand" href="/">
        <span class="wordmark">NÉOS</span>
        <span class="brand-sep"></span>
        <span class="brand-name">Neos75</span>
      </a>
      <nav class="nav-links" aria-label="导航">
        <a href="#screen">屏幕</a>
        <a href="#keyboard">键盘</a>
        <a href="#download">下载</a>
        <a href="https://github.com/${escapeHtml(repoSlug)}" rel="noopener noreferrer">GitHub</a>
      </nav>
      <div class="dots" role="group" aria-label="切换配色">
        <button type="button" class="theme-dot active" data-t="hades" title="哈迪斯" aria-label="切换至哈迪斯配色"></button>
        <button type="button" class="theme-dot" data-t="selene" title="塞勒涅" aria-label="切换至塞勒涅配色"></button>
        <button type="button" class="theme-dot" data-t="venus" title="维纳斯" aria-label="切换至维纳斯配色"></button>
        <button type="button" class="theme-dot" data-t="athena" title="雅典娜" aria-label="切换至雅典娜配色"></button>
      </div>
    </div>
  </header>

  <main class="wrap">
    <!-- Act 1: Hero + Real 480x360 Live Screen -->
    <section id="screen" class="hero">
      <h1>AULA Neos75 桌面端</h1>
      <p class="hero-sub">狼蛛 Neos75 480×360 实时网页上屏，与 1:1 实物 VIA 键盘控制。</p>
      <div class="cta-row">${heroCtaHtml}</div>
      <div class="hero-meta" id="hero-meta">${heroVerLabel ? `${escapeHtml(heroVerLabel)} · ` : ""}GPL-3.0 开源免费 · 国内直连</div>

      <div class="screen-stage">
        <div class="bezel">
          <div class="mirror" id="mirror-box">
            <iframe class="lcd-frame" id="live-lcd-frame" title="Neos75 480x360 实时屏幕" src="${initialDemoSrc}"></iframe>
          </div>
        </div>
        <div class="pager">
          <button type="button" class="knob-step" id="knob-prev" aria-label="上一页">‹</button>
          <div class="page-tabs" id="page-tabs">${pageTabsHtml}</div>
          <button type="button" class="knob-step" id="knob-next" aria-label="下一页">›</button>
        </div>
        <div class="stage-caption" id="stage-caption">Page 7 · Hi-Fi 音频频谱</div>
      </div>
    </section>

    <!-- Act 2: 1:1 Physical Keyboard -->
    <section id="keyboard" class="section">
      <div class="section-head">
        <h2>1:1 实物改键</h2>
        <p>改键、双旋钮、宏与 44 种灯效，直写键盘本体。</p>
      </div>
      <div class="kb-stage" id="kb-stage"></div>
      <div class="finish-bar" role="group" aria-label="选择键盘配色">
        <button type="button" class="finish-btn active" data-t="hades"><span class="finish-swatch"></span>哈迪斯</button>
        <button type="button" class="finish-btn" data-t="selene"><span class="finish-swatch"></span>塞勒涅</button>
        <button type="button" class="finish-btn" data-t="venus"><span class="finish-swatch"></span>维纳斯</button>
        <button type="button" class="finish-btn" data-t="athena"><span class="finish-swatch"></span>雅典娜</button>
      </div>
      <div class="kb-hint" id="kb-hint">点击按键或旋钮体验交互</div>
    </section>

    <!-- Act 3: Three Quiet Pillars -->
    <section class="pillars" aria-label="核心特性">
      <div class="pillar">
        <h3>纯内存驱动</h3>
        <p>实时屏幕页面只在 RAM 中运行，不损耗闪存，原厂 1–6 页完整保留。</p>
      </div>
      <div class="pillar">
        <h3>安全可还原</h3>
        <p>安装包内置固件补丁与全量备份，随时可无损恢复出厂状态。</p>
      </div>
      <div class="pillar">
        <h3>面向 AI 扩展</h3>
        <p>内置本地接口与 Skill，用自然语言即可生成并热重载专属小屏页。</p>
      </div>
    </section>

    <!-- Act 4: Download -->
    <section id="download" class="section">
      <div class="section-head">
        <h2>下载</h2>
        <p>国内高速直连，安装后支持应用内自动更新。</p>
      </div>
      <div class="dl-wrap">
        ${preferPan ? `${panRowHtml}\n        ${downloadCardsHtml}` : `${downloadCardsHtml}\n        ${panRowHtml}`}
        <div class="quiet-folds">
          <details class="quiet-fold">
            <summary>macOS 首次打开提示「无法验证」？</summary>
            <div class="quiet-fold-body">
              开源软件未购买商业签名，拖入「应用程序」后在终端执行一次即可：
              <div class="cmd-row">
                <code id="mac-cmd">xattr -cr /Applications/Neos75Screen.app</code>
                <button type="button" class="copy-btn" id="copy-mac-cmd">复制</button>
              </div>
            </div>
          </details>${faqFoldsHtml}
          ${renderHistoryDisclosure(recent, repoSlug, downloadOrigin)}
        </div>
      </div>
    </section>
  </main>

  <footer>
    <div class="wrap foot">
      <span>狼蛛 AULA Neos75 屏幕 · 开源社区项目（GPL-3.0），非官方驱动</span>
      <div class="foot-links">
        <a href="https://github.com/${escapeHtml(repoSlug)}" rel="noopener noreferrer">GitHub</a>
        <a href="https://github.com/${escapeHtml(repoSlug)}/releases" rel="noopener noreferrer">Releases</a>
        <a href="https://github.com/${escapeHtml(repoSlug)}/blob/main/CHANGELOG.md" rel="noopener noreferrer">更新日志</a>
        <a href="https://github.com/${escapeHtml(repoSlug)}/blob/main/design/SOURCES.md" rel="noopener noreferrer">致谢与来源</a>
        <a href="https://github.com/${escapeHtml(repoSlug)}/issues" rel="noopener noreferrer">反馈</a>
      </div>
    </div>
  </footer>

  <script>
  (function () {
    var PAGES = ${JSON.stringify(DEMO_PAGES)};
    var HERO_ASSETS = ${JSON.stringify(heroAssets).replace(/</g, "\\u003c")};
    var PREFER_PAN = ${preferPan ? "true" : "false"};

    // 1. Official 4 colorway switcher (synced across top dots and finish picker)
    var root = document.documentElement;
    var themeControls = document.querySelectorAll("[data-t]");
    function setTheme(t) {
      if (["hades", "selene", "venus", "athena"].indexOf(t) < 0) t = "hades";
      root.setAttribute("data-theme", t);
      themeControls.forEach(function (el) { el.classList.toggle("active", el.getAttribute("data-t") === t); });
      try { localStorage.setItem("neos75_site_theme", t); } catch (_) {}
    }
    try {
      var saved = localStorage.getItem("neos75_site_theme");
      if (saved) setTheme(saved);
    } catch (_) {}
    themeControls.forEach(function (el) {
      el.addEventListener("click", function () { setTheme(el.getAttribute("data-t")); });
    });

    // 2. Detect OS + CPU architecture (Client Hints -> UA -> WebGL GPU fallback)
    function detectOs() {
      var uad = navigator.userAgentData;
      var plat = (uad && uad.platform) || navigator.platform || "";
      var ua = navigator.userAgent || "";
      if (/Mac|Macintosh/i.test(plat) || /Macintosh|Mac OS X/i.test(ua)) return "mac";
      if (/Win/i.test(plat) || /Windows/i.test(ua)) return "win";
      return null;
    }

    function detectArchSync(os) {
      var ua = navigator.userAgent || "";
      if (/arm64|aarch64|Windows NT.*ARM/i.test(ua)) return { arch: "arm64", exact: true };
      if (os === "mac") {
        try {
          var c = document.createElement("canvas");
          var gl = c.getContext("webgl") || c.getContext("experimental-webgl");
          if (gl) {
            var ext = gl.getExtension("WEBGL_debug_renderer_info");
            var r = ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || "") : String(gl.getParameter(gl.RENDERER) || "");
            if (/Apple M\\d/i.test(r)) return { arch: "arm64", exact: true };
            if (/Intel|AMD|Radeon|NVIDIA/i.test(r)) return { arch: "x64", exact: true };
          }
        } catch (_) {}
        return { arch: "arm64", exact: false };
      }
      if (os === "win") return { arch: "x64", exact: false };
      return { arch: null, exact: false };
    }

    function applyDetectedPlatform(os, arch, exact) {
      if (!os || !arch) return;
      var key = os + "-" + arch;
      var asset = HERO_ASSETS[key] || HERO_ASSETS[os + "-" + (os === "mac" ? "arm64" : "x64")];
      var wBtn = document.getElementById("hero-dl-win");
      var mBtn = document.getElementById("hero-dl-mac");
      if (wBtn && mBtn && asset) {
        var primaryBtn = os === "mac" ? mBtn : wBtn;
        var otherBtn = os === "mac" ? wBtn : mBtn;
        primaryBtn.href = asset.href;
        primaryBtn.textContent = exact ? asset.btn : (os === "mac" ? "下载 macOS 版" : "下载 Windows 版");
        primaryBtn.classList.add("primary");
        otherBtn.classList.remove("primary");
        var ctaRow = primaryBtn.parentElement;
        if (ctaRow && ctaRow.firstElementChild !== primaryBtn) {
          ctaRow.insertBefore(primaryBtn, ctaRow.firstElementChild);
        }
      }
      var meta = document.getElementById("hero-meta");
      if (meta && PREFER_PAN && asset && asset.file) {
        if (!meta.getAttribute("data-base")) meta.setAttribute("data-base", meta.textContent || "");
        meta.textContent = (meta.getAttribute("data-base") || "") + " · 推荐 " + asset.file;
      }
      var dlWrap = document.querySelector("#download .dl-wrap");
      var allCards = dlWrap ? Array.prototype.slice.call(dlWrap.querySelectorAll(".dl-card")) : [];
      var highlightedCard = dlWrap ? dlWrap.querySelector('.dl-card[data-card-role="highlighted"]') : null;
      var stableCards = allCards.filter(function (c) { return c.getAttribute("data-card-role") === "stable"; });
      var candidateCards = highlightedCard ? [highlightedCard] : (stableCards.length ? stableCards : allCards);
      var primaryCard = candidateCards.find(function (c) {
        return !!c.querySelector('.dl-row[data-os="' + os + '"]');
      }) || candidateCards[0] || null;
      if (primaryCard) {
        if (!highlightedCard && stableCards.length > 1 && primaryCard.getAttribute("data-card-role") === "stable" && stableCards[0] !== primaryCard) {
          dlWrap.insertBefore(primaryCard, stableCards[0]);
        }
        var matchRow = primaryCard.querySelector('.dl-row[data-os="' + os + '"][data-arch="' + arch + '"]')
          || primaryCard.querySelector('.dl-row[data-os="' + os + '"]');
        if (matchRow) {
          allCards.forEach(function (card) {
            card.querySelectorAll(".dl-row").forEach(function (r) {
              r.classList.remove("is-recommended");
              var old = r.querySelector(".rec-badge");
              if (old) old.remove();
              var pill = r.querySelector(".pill");
              if (pill && !PREFER_PAN) pill.classList.remove("primary");
            });
          });
          matchRow.classList.add("is-recommended");
          var strong = matchRow.querySelector(".dl-info strong");
          if (strong) {
            var b = document.createElement("span");
            b.className = "rec-badge";
            b.textContent = exact ? "当前设备" : "推荐";
            strong.appendChild(b);
          }
          var matchPill = matchRow.querySelector(".pill");
          if (matchPill && !PREFER_PAN) matchPill.classList.add("primary");
          var rowsWrap = matchRow.parentElement;
          if (rowsWrap && rowsWrap.firstElementChild !== matchRow) {
            rowsWrap.insertBefore(matchRow, rowsWrap.firstElementChild);
          }
        }
      }
    }

    (function initPlatformDetect() {
      var os = detectOs();
      if (!os) return;
      var fallback = detectArchSync(os);
      applyDetectedPlatform(os, fallback.arch, fallback.exact);
      var uad = navigator.userAgentData;
      if (uad && typeof uad.getHighEntropyValues === "function") {
        uad.getHighEntropyValues(["architecture", "platform"]).then(function (hints) {
          var hPlat = String((hints && hints.platform) || "").toLowerCase();
          var hOs = hPlat.indexOf("mac") >= 0 ? "mac" : (hPlat.indexOf("win") >= 0 ? "win" : os);
          var rawArch = String((hints && hints.architecture) || "").toLowerCase();
          if (rawArch === "arm" || rawArch === "arm64") {
            applyDetectedPlatform(hOs, "arm64", true);
          } else if (rawArch === "x86" || rawArch === "x86_64" || rawArch === "x64") {
            applyDetectedPlatform(hOs, "x64", true);
          }
        }).catch(function () {});
      }
    })();

    try {
      if (new URLSearchParams(location.search).has("tag") && !location.hash) {
        var dlSec = document.getElementById("download");
        if (dlSec) dlSec.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } catch (_) {}

    // 3. Copy macOS xattr command
    var copyBtn = document.getElementById("copy-mac-cmd");
    if (copyBtn) {
      copyBtn.addEventListener("click", function () {
        var el = document.getElementById("mac-cmd");
        if (!el || !navigator.clipboard) return;
        navigator.clipboard.writeText(el.textContent || "").then(function () {
          copyBtn.textContent = "已复制";
          setTimeout(function () { copyBtn.textContent = "复制"; }, 1600);
        });
      });
    }

    // 4. Real 480x360 iframe scaling + live window.neos75Update() feed
    var mirrorBox = document.getElementById("mirror-box");
    var lcdFrame = document.getElementById("live-lcd-frame");
    var caption = document.getElementById("stage-caption");
    var tabBtns = document.querySelectorAll("#page-tabs [data-page-idx]");
    var curIdx = 0;

    function scaleLcd() {
      if (!mirrorBox || !lcdFrame) return;
      var w = mirrorBox.clientWidth;
      if (w > 0) lcdFrame.style.transform = "scale(" + (w / 480) + ")";
    }
    scaleLcd();
    if (typeof ResizeObserver !== "undefined" && mirrorBox) {
      new ResizeObserver(scaleLcd).observe(mirrorBox);
    }
    window.addEventListener("resize", scaleLcd);

    function syncKbLcdLabel() {
      var kbLcdLbl = document.getElementById("kb-lcd-page");
      if (kbLcdLbl && PAGES[curIdx]) kbLcdLbl.textContent = "Page " + PAGES[curIdx].page + " · " + PAGES[curIdx].short;
    }

    function selectPage(idx) {
      curIdx = (idx + PAGES.length) % PAGES.length;
      var p = PAGES[curIdx];
      tabBtns.forEach(function (b, i) { b.classList.toggle("active", i === curIdx); });
      var demoSrc = ${demoCleanUrl ? '"/demo/neos/" + p.file.replace(/\\.html$/, "/")' : '"/demo/neos/" + p.file + "?page=" + p.page'};
      if (lcdFrame) lcdFrame.src = demoSrc;
      if (caption) caption.textContent = "Page " + p.page + " · " + p.title;
      syncKbLcdLabel();
    }
    tabBtns.forEach(function (b) {
      b.addEventListener("click", function () { selectPage(Number(b.getAttribute("data-page-idx")) || 0); });
    });
    var prevBtn = document.getElementById("knob-prev");
    var nextBtn = document.getElementById("knob-next");
    if (prevBtn) prevBtn.addEventListener("click", function () { selectPage(curIdx - 1); });
    if (nextBtn) nextBtn.addEventListener("click", function () { selectPage(curIdx + 1); });

    var t = 0;
    var songPos = 134;
    function pushLiveFrame() {
      t += 0.14;
      songPos = (songPos + 0.08) % 248;
      if (!lcdFrame || !lcdFrame.contentWindow || typeof lcdFrame.contentWindow.neos75Update !== "function") return;
      var spec = [];
      for (var i = 0; i < 24; i++) {
        var env = 1 - Math.abs(i - 8.5) / 18;
        var wave = 0.45 + 0.34 * Math.sin(t * 1.65 + i * 0.48) + 0.22 * Math.cos(t * 2.3 - i * 0.27);
        spec.push(Math.max(0.06, Math.min(0.98, wave * env)));
      }
      var cpu = Math.round(32 + 16 * Math.sin(t * 0.22) + 6 * Math.cos(t * 0.55));
      var gpu = Math.round(54 + 18 * Math.cos(t * 0.19) + 5 * Math.sin(t * 0.41));
      var mem = Math.round(58 + 4 * Math.sin(t * 0.09));
      var net = Number((14.2 + 8.6 * Math.abs(Math.sin(t * 0.25))).toFixed(1));
      var p = PAGES[curIdx];
      try {
        lcdFrame.contentWindow.neos75Update({
          now: Date.now(),
          page_label: "Page " + p.page,
          cpu: cpu, gpu: gpu, mem: mem, temp: 54 + Math.round(3 * Math.sin(t * 0.15)),
          temp_source: "gpu", disk: 34, net: net,
          has_media: true, playing: true,
          title: "Aerial Cartography", artist: "Low Tide Orchestra", album: "Coastlines",
          pos: songPos, dur: 248,
          lvl_l: spec[4], lvl_r: spec[10], spec: spec,
          kb_battery: 86, kb_charging: true, kb_link: 4
        });
      } catch (_) {}
    }
    if (lcdFrame) lcdFrame.addEventListener("load", pushLiveFrame);
    setInterval(pushLiveFrame, 80);

    // 5. Real 1:1 Physical AULA Neos75 Keyboard (same layout matrix as app/renderer/keyboard.js)
    var MAIN_ROWS = [
      [["Esc",1,"mod"],["F1",1,"mod"],["F2",1,"mod"],["F3",1,"mod"],["F4",1,"mod"],["F5",1,"mod"],["F6",1,"mod"],["F7",1,"mod"],["F8",1,"mod"],["F9",1,"mod"],["F10",1,"mod"],["F11",1,"mod"],["F12",1,"mod"],["Prt",1,"mod"],["Ins",1,"mod"],["Del",1,"mod"]],
      [["~",1,"mod"],["1",1],["2",1],["3",1],["4",1],["5",1],["6",1],["7",1],["8",1],["9",1],["0",1],["-",1],["=",1],["←",2,"mod"],["Home",1,"mod"]],
      [["Tab",1.5,"mod"],["Q",1],["W",1],["E",1],["R",1],["T",1],["Y",1],["U",1],["I",1],["O",1],["P",1],["[",1],["]",1],["\\\\",1.5,"mod"],["End",1,"mod"]],
      [["Caps",1.75,"mod"],["A",1],["S",1],["D",1],["F",1],["G",1],["H",1],["J",1],["K",1],["L",1],[";",1],["'",1],["Enter",2.25,"mod"],["PgUp",1,"mod"]],
      [["Shift",2.25,"mod"],["Z",1],["X",1],["C",1],["V",1],["B",1],["N",1],["M",1],[",",1],[".",1],["/",1],["Shift",1.75,"mod"],["↑",1,"mod"],["PgDn",1,"mod"]],
      [["Ctrl",1.25,"mod"],["Win",1.25,"mod"],["Alt",1.25,"mod"],["Space",6.25,"mod"],["Alt",1,"mod"],["Fn",1,"mod"],["Ctrl",1,"mod"],["←",1,"mod"],["↓",1,"mod"],["→",1,"mod"]]
    ];
    var kbStage = document.getElementById("kb-stage");
    var kbHint = document.getElementById("kb-hint");
    if (kbStage) {
      var chassis = document.createElement("div");
      chassis.className = "neos-chassis";
      var brand = document.createElement("div");
      brand.className = "neos-brand";
      brand.textContent = "AULA";
      chassis.appendChild(brand);

      var body = document.createElement("div");
      body.className = "neos-body";
      var well = document.createElement("div");
      well.className = "neos-main-well";
      var keys = document.createElement("div");
      keys.className = "neos-keys";
      var selectedBtn = null;

      function markSel(btn, note) {
        if (selectedBtn) selectedBtn.classList.remove("sel");
        selectedBtn = btn;
        btn.classList.add("sel");
        if (kbHint) kbHint.textContent = note;
      }

      MAIN_ROWS.forEach(function (row, y) {
        var x = 0;
        row.forEach(function (def) {
          var lbl = def[0], w = def[1], extra = def[2] || "";
          var b = document.createElement("button");
          b.type = "button";
          b.className = "kb-key" + (extra ? " " + extra : "");
          b.textContent = lbl;
          b.style.left = "calc(" + x + " * (100% / 16) + 2px)";
          b.style.top = "calc(" + y + " * (100% / 6) + 2px)";
          b.style.width = "calc(" + w + " * (100% / 16) - 4px)";
          b.style.height = "calc((100% / 6) - 4px)";
          b.addEventListener("click", function () {
            markSel(b, "「" + lbl + "」· 桌面端支持改键、宏与高级键");
          });
          keys.appendChild(b);
          x += w;
        });
      });
      well.appendChild(keys);

      var right = document.createElement("div");
      right.className = "neos-right";

      var kz = document.createElement("div");
      kz.className = "neos-knob-zone";
      kz.innerHTML = '<div class="neos-knob-bridge"></div><span class="neos-knob-tag vol">音量</span><span class="neos-knob-tag scr">屏幕</span><div class="neos-leds"><i></i><i></i><i></i></div>';
      var volK = document.createElement("button");
      volK.type = "button"; volK.className = "kb-key neos-knob vol-knob"; volK.innerHTML = "<span>静音</span>";
      volK.addEventListener("click", function () {
        markSel(volK, "音量旋钮 · 支持 5 种电脑端自定义手势");
      });
      var scrK = document.createElement("button");
      scrK.type = "button"; scrK.className = "kb-key neos-knob scr-knob"; scrK.innerHTML = "<span>切页</span>";
      scrK.addEventListener("click", function () {
        selectPage(curIdx + 1);
        markSel(scrK, "屏幕旋钮 · 已切换至 Page " + PAGES[curIdx].page + "（" + PAGES[curIdx].title + "）");
      });
      kz.appendChild(volK); kz.appendChild(scrK);

      var ms = document.createElement("div");
      ms.className = "neos-media-strip";
      [["m1", "«", "上一曲"], ["m2", "⏯", "播放 / 暂停"], ["m3", "»", "下一曲"]].forEach(function (m) {
        var b = document.createElement("button");
        b.type = "button"; b.className = "kb-key neos-media " + m[0];
        b.innerHTML = '<span class="media-disc">' + m[1] + "</span>";
        b.addEventListener("click", function () {
          markSel(b, "多媒体键「" + m[2] + "」· 支持 VIA 自由改键");
        });
        ms.appendChild(b);
      });

      var mr = document.createElement("div");
      mr.className = "neos-mid-row";
      var rk = document.createElement("button");
      rk.type = "button"; rk.className = "kb-key neos-round special"; rk.textContent = "M1";
      rk.addEventListener("click", function () {
        markSel(rk, "同心圆独立键 · 可绑定宏或高级键");
      });
      var badge = document.createElement("div");
      badge.className = "neos-badge"; badge.textContent = "NÉOS";
      mr.appendChild(rk); mr.appendChild(badge);

      var lcd = document.createElement("button");
      lcd.type = "button"; lcd.className = "neos-lcd";
      lcd.innerHTML = '<strong>NÉOS</strong><span id="kb-lcd-page">Page 7 · 频谱</span>';
      lcd.addEventListener("click", function () {
        var s = document.getElementById("screen");
        if (s) s.scrollIntoView({ behavior: "smooth", block: "start" });
      });

      right.appendChild(kz); right.appendChild(ms); right.appendChild(mr); right.appendChild(lcd);
      body.appendChild(well); body.appendChild(right);
      chassis.appendChild(body);
      kbStage.appendChild(chassis);
      syncKbLcdLabel();
    }
  })();
  </script>
</body>
</html>`;
}
