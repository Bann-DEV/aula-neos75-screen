// Auto-updater backed by electron-updater (Windows NSIS: SHA-512 verification, .blockmap differential download,
// Electron net system-proxy support, native silent NSIS upgrade & relaunch), with Cloudflare Worker mirror
// auto-fallback for mainland China users and graceful GitHub Releases API fallback on macOS / dev builds.
"use strict";

const REPO_OWNER = "Tsukumi233";
const REPO_NAME = "aula-neos75-screen";
const REPO_SLUG = `${REPO_OWNER}/${REPO_NAME}`;
// Cloudflare Worker mirror domain for mainland China fallback & standalone download page.
const DEFAULT_MIRROR_HOST = "keyboard.hotaron.top";
const RELEASES_PAGE = `https://github.com/${REPO_SLUG}/releases`;
const VALID_HOST_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i;
const AUTO_GITHUB_TIMEOUT_MS = 6000;
const DEFAULT_FETCH_TIMEOUT_MS = 10000;
const SEMVER_RE = /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$/;

/** @param {unknown} raw @returns {string | null} */
function normalizeMirrorHost(raw) {
  if (typeof raw !== "string") return null;
  let cleaned = raw.trim().replace(/^https?:\/\//i, "").replace(/\/+$/, "").toLowerCase();
  if (!cleaned || cleaned.includes("/") || cleaned.includes(":") || cleaned.includes("@")) return null;
  if (cleaned === "github.com" || cleaned === "api.github.com") return null;
  return VALID_HOST_RE.test(cleaned) ? cleaned : null;
}

/**
 * @param {unknown} explicitHost
 * @param {NodeJS.ProcessEnv | Record<string, string | undefined> | null | undefined} [env]
 * @returns {string}
 */
function resolveMirrorHost(explicitHost, env) {
  return (
    normalizeMirrorHost(explicitHost)
    || normalizeMirrorHost(env && env.NEOS75_UPDATE_MIRROR_HOST)
    || DEFAULT_MIRROR_HOST
  );
}

/**
 * Resolve persisted or requested update source preference.
 * @param {unknown} source
 * @returns {UpdateSource}
 */
function resolveUpdateSource(source) {
  if (source === "mirror" || source === "github" || source === "auto") return source;
  return "auto";
}

/** @param {string} v */
function parseSemver(v) {
  const m = String(v || "").trim().match(SEMVER_RE);
  if (!m) return null;
  return {
    nums: [BigInt(m[1]), BigInt(m[2]), BigInt(m[3])],
    pre: m[4] ? m[4].split(".") : [],
  };
}

/** @param {unknown} v @returns {boolean} */
function isPrereleaseVersion(v) {
  const parsed = parseSemver(String(v || ""));
  return !!(parsed && parsed.pre.length > 0);
}

/**
 * Resolve effective update channel: explicit setting takes precedence, otherwise infer from current build.
 * @param {unknown} channel
 * @param {string} [currentVersion]
 * @returns {UpdateChannel}
 */
function resolveUpdateChannel(channel, currentVersion) {
  if (channel === "stable" || channel === "beta") return channel;
  return isPrereleaseVersion(currentVersion) ? "beta" : "stable";
}

/**
 * @param {string} a
 * @param {string} b
 * @returns {-1 | 0 | 1 | null}
 */
function compareSemver(a, b) {
  const pa = parseSemver(a), pb = parseSemver(b);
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
    const ai = pa.pre[i], bi = pb.pre[i];
    if (ai === bi) continue;
    const aNum = /^\d+$/.test(ai), bNum = /^\d+$/.test(bi);
    if (aNum && bNum) {
      const ba = BigInt(ai), bb = BigInt(bi);
      return ba < bb ? -1 : 1;
    }
    if (aNum !== bNum) return aNum ? -1 : 1;
    return ai < bi ? -1 : 1;
  }
  return 0;
}

/** @param {unknown} raw @returns {string} */
function normalizeArch(raw) {
  const s = String(raw || "").trim().toLowerCase();
  if (s === "amd64" || s === "x86_64" || s === "x64") return "x64";
  if (s === "aarch64" || s === "arm64") return "arm64";
  if (s === "x86" || s === "ia32" || s === "win32") return "ia32";
  return s || "x64";
}

/**
 * Detect explicit architecture tag (`x64` / `arm64` / `ia32`) from an installer filename or URL.
 * Returns `null` for legacy un-tagged Windows installers (`Neos75Screen-Setup-1.7.5.exe`).
 * @param {unknown} raw
 * @returns {string | null}
 */
function detectInstallerArch(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null;
  const base = raw.split(/[\\/]/).pop() || raw;
  const stem = base.replace(/(?:\.(?:exe|dmg|zip|blockmap))+$/i, "");
  const m = stem.match(/-(x64|arm64|ia32|amd64|x86_64|aarch64)$/i);
  return m ? normalizeArch(m[1]) : null;
}

/**
 * Extract the SemVer version from an installer filename, stripping trailing arch suffix (`-x64` / `-arm64`).
 * @param {unknown} fileName
 * @returns {string | null}
 */
function extractVersionFromInstallerName(fileName) {
  if (typeof fileName !== "string" || !fileName.trim()) return null;
  const base = fileName.split(/[\\/]/).pop() || fileName;
  const stem = base
    .replace(/(?:\.(?:exe|dmg|zip|blockmap))+$/i, "")
    .replace(/-(?:x64|arm64|ia32|amd64|x86_64|aarch64|universal)$/i, "");
  const m = stem.match(/(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)$/);
  return m && parseSemver(m[1]) ? m[1] : null;
}

/**
 * Select the matching release asset for the current platform and CPU architecture.
 * - macOS: strictly matches `-${arch}.dmg` / `-${arch}.zip` (never cross-arch).
 * - Windows x64: prefers `-x64.exe`, falls back to legacy un-tagged `.exe`.
 * - Windows non-x64 (e.g. arm64): strictly matches `-${arch}.exe` (never falls back to x64).
 * @param {any[]} assets
 * @param {string} latest
 * @param {{ mac: boolean, arch: string }} target
 */
function selectAssetForPlatformArch(assets, latest, { mac, arch }) {
  const normArch = normalizeArch(arch);
  const expectedNames = mac
    ? [`Neos75Screen-${latest}-${normArch}.dmg`, `Neos75Screen-${latest}-${normArch}.zip`]
    : (normArch === "x64"
      ? [`Neos75Screen-Setup-${latest}-x64.exe`, `Neos75Screen-Setup-${latest}.exe`]
      : [`Neos75Screen-Setup-${latest}-${normArch}.exe`]);
  return expectedNames
    .map(name => assets.find(a => a && a.name === name))
    .find(Boolean) || null;
}

/**
 * Select the matching `.exe` entry from an electron-updater manifest (`latest.yml` / `beta.yml`)
 * for the running Windows architecture, preventing cross-arch overwrites (e.g. x64 onto arm64).
 * @param {any[]} files
 * @param {unknown} infoPath
 * @param {string} arch
 * @returns {{ url: string, size?: number } | null}
 */
function selectManifestExeForArch(files, infoPath, arch) {
  const normArch = normalizeArch(arch);
  /** @type {Array<{ url: string, size?: number }>} */
  const candidates = (Array.isArray(files) ? files : [])
    .filter((/** @type {any} */ f) => f && typeof f.url === "string" && f.url.toLowerCase().endsWith(".exe"));
  if (!candidates.length && typeof infoPath === "string" && infoPath.toLowerCase().endsWith(".exe")) {
    candidates.push({ url: infoPath });
  }
  const exact = candidates.find(f => detectInstallerArch(f.url) === normArch);
  if (exact) return exact;
  if (normArch === "x64") {
    return candidates.find(f => detectInstallerArch(f.url) === null) || null;
  }
  return null;
}

/**
 * Whether a GitHub Release contains at least one installer asset for the target OS (`mac` vs Windows).
 * Keeps Windows-only and macOS-only releases isolated from each other while preserving same-platform
 * CPU architecture guards (e.g. x64-only Windows release still warns arm64 Windows).
 * @param {any} rel
 * @param {{ mac: boolean }} target
 * @returns {boolean}
 */
function releaseHasPlatformAssets(rel, { mac }) {
  if (!rel || typeof rel !== "object" || !Array.isArray(rel.assets)) return false;
  return rel.assets.some((/** @type {any} */ a) => {
    if (!a || typeof a.name !== "string") return false;
    const name = a.name.toLowerCase();
    return mac ? (name.endsWith(".dmg") || name.endsWith(".zip")) : name.endsWith(".exe");
  });
}

/**
 * Pick the highest valid SemVer non-draft release from GitHub's /releases list.
 * Optionally filters to stable-only releases and/or releases that ship installers for a specific OS.
 * @param {unknown} list
 * @param {{ stableOnly?: boolean, mac?: boolean }} [opts]
 */
function selectLatestReleaseFromList(list, opts = {}) {
  if (!Array.isArray(list)) throw new Error("远端发布列表格式无效");
  const stableOnly = Boolean(opts && opts.stableOnly);
  const filterPlatform = Boolean(opts && typeof opts.mac === "boolean");
  const targetMac = Boolean(opts && opts.mac);
  /** @type {any} */
  let best = null;
  for (const rel of list) {
    if (!rel || typeof rel !== "object" || rel.draft) continue;
    const tag = typeof rel.tag_name === "string" ? rel.tag_name.trim() : "";
    const parsed = parseSemver(tag);
    if (!parsed) continue;
    const isPre = Boolean(rel.prerelease) || parsed.pre.length > 0;
    if (stableOnly && isPre) continue;
    if (filterPlatform && !releaseHasPlatformAssets(rel, { mac: targetMac })) continue;
    if (!best) {
      best = rel;
      continue;
    }
    const cmp = compareSemver(tag, String(best.tag_name || ""));
    if (cmp !== null && (cmp > 0 || (cmp === 0 && best.prerelease && !rel.prerelease))) best = rel;
  }
  return best;
}

/**
 * Determine which electron-updater manifest file exists on a GitHub Release.
 * Returns `{ available: true, manifestChannel: null }` for default `latest.yml`,
 * `{ available: true, manifestChannel: "<pre>" }` if only `<pre>.yml` is present,
 * or `{ available: false, manifestChannel: null }` when `rel.assets` lacks any matching `.yml`.
 * @param {any} rel
 * @param {{ nums: bigint[], pre: string[] }} parsedLatest
 * @returns {{ available: boolean, manifestChannel: string | null }}
 */
function resolveManifestChannelForRelease(rel, parsedLatest) {
  if (!rel || !Array.isArray(rel.assets)) {
    return { available: true, manifestChannel: null };
  }
  const names = new Set(
    rel.assets
      .filter((/** @type {any} */ a) => a && typeof a.name === "string")
      .map((/** @type {any} */ a) => a.name.toLowerCase()),
  );
  if (names.has("latest.yml")) {
    return { available: true, manifestChannel: null };
  }
  if (parsedLatest.pre.length > 0) {
    const preId = parsedLatest.pre[0];
    if (/^[0-9a-z-]+$/i.test(preId) && names.has(`${preId.toLowerCase()}.yml`)) {
      return { available: true, manifestChannel: preId };
    }
  }
  return { available: false, manifestChannel: null };
}

/**
 * @param {unknown} rawUrl
 * @param {string[]} allowedHosts
 */
function isAllowedGitHubUrl(rawUrl, allowedHosts) {
  if (typeof rawUrl !== "string") return false;
  try {
    const u = new URL(rawUrl);
    if (u.protocol !== "https:") return false;
    if (u.username || u.password || u.port) return false;
    if (!allowedHosts.includes(u.hostname)) return false;
    return true;
  } catch {
    return false;
  }
}

/**
 * @param {unknown} rawUrl
 * @param {string} [mirrorHost]
 */
function isAllowedReleaseUrl(rawUrl, mirrorHost = DEFAULT_MIRROR_HOST) {
  if (isAllowedGitHubUrl(rawUrl, ["github.com"])) {
    const u = new URL(/** @type {string} */ (rawUrl));
    const prefix = `/${REPO_SLUG}/releases`;
    return u.pathname === prefix || u.pathname.startsWith(`${prefix}/`);
  }
  const host = normalizeMirrorHost(mirrorHost);
  if (host && isAllowedGitHubUrl(rawUrl, [host])) {
    const u = new URL(/** @type {string} */ (rawUrl));
    const prefix = `/${REPO_SLUG}/releases`;
    return (
      u.pathname === "/"
      || u.pathname === "/download"
      || u.pathname === "/index.html"
      || u.pathname === prefix
      || u.pathname.startsWith(`${prefix}/`)
    );
  }
  return false;
}

/**
 * @param {unknown} rawUrl
 * @param {string} [mirrorHost]
 */
function canonicalReleaseUrl(rawUrl, mirrorHost = DEFAULT_MIRROR_HOST) {
  return isAllowedReleaseUrl(rawUrl, mirrorHost) ? new URL(/** @type {string} */ (rawUrl)).href : null;
}

/**
 * Normalize Markdown or GitHub Atom HTML release notes into safe plain text.
 * @param {unknown} raw
 * @returns {string}
 */
function normalizeReleaseNotes(raw) {
  let text = "";
  if (typeof raw === "string") {
    text = raw;
  } else if (Array.isArray(raw)) {
    text = raw
      .map(item => (item && typeof item === "object" && typeof item.note === "string" ? item.note : ""))
      .filter(Boolean)
      .join("\n");
  }
  if (!text) return "";
  if (/<[a-z][\s\S]*>/i.test(text)) {
    text = text
      .replace(/\r\n/g, "\n")
      .replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1>/gi, "")
      .replace(/<li\b[^>]*>/gi, "\n- ")
      .replace(/<br\s*\/?>/gi, "\n")
      .replace(/<\/(?:p|div|h[1-6]|li|ul|ol)>/gi, "\n")
      .replace(/<[^>]+>/g, "")
      .replace(/&nbsp;/gi, " ")
      .replace(/&amp;/gi, "&")
      .replace(/&lt;/gi, "<")
      .replace(/&gt;/gi, ">")
      .replace(/&quot;/gi, '"')
      .replace(/&#39;|&apos;/gi, "'");
  }
  return text
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map(line => line.trimEnd())
    .filter((line, idx, arr) => line.trim() !== "" || (idx > 0 && arr[idx - 1].trim() !== ""))
    .join("\n")
    .trim()
    .slice(0, 1200);
}

/** @param {any} err */
function isMetadataFallbackError(err) {
  if (!err) return false;
  if (err.code === "ERR_UPDATER_CHANNEL_FILE_NOT_FOUND" || err.code === "ERR_UPDATER_INVALID_RELEASE_FEED") {
    return true;
  }
  const msg = String(err.message || err);
  if (/Cannot find [a-z0-9_.-]+\.yml/i.test(msg) || /ERR_UPDATER_CHANNEL_FILE_NOT_FOUND/i.test(msg)) {
    return true;
  }
  if (err.code === "ENOENT" && /app-update\.yml/i.test(msg)) {
    return true;
  }
  return false;
}

/** @param {any} err */
function isFallbackEligibleError(err) {
  if (!err || isMetadataFallbackError(err)) return false;
  if (err.cancelled || err.canceled || err.name === "CancellationError") return false;
  const code = String(err.code || "");
  const raw = err instanceof Error ? (err.message || String(err)) : String(err || "");
  const combined = `${code} ${raw}`;
  if (/ERR_CHECKSUM_MISMATCH|sha512 checksum mismatch|ERR_UPDATER_INVALID_SIGNATURE|not signed by the application owner|ENOSPC|EACCES|EPERM|EBUSY|ERR_INTERNET_DISCONNECTED|HTTP 404|statusCode=404|ERR_UPDATER_NO_PUBLISHED_VERSIONS/i.test(combined)) {
    return false;
  }
  return /ERR_CONNECTION_TIMED_OUT|ETIMEDOUT|ERR_TIMED_OUT|请求超时|AbortError|TimeoutError|ERR_UPDATER_PROBE_TIMEOUT|ERR_NAME_NOT_RESOLVED|ENOTFOUND|ERR_ADDRESS_UNREACHABLE|EAI_AGAIN|ERR_CONNECTION_RESET|ERR_CONNECTION_REFUSED|ERR_CONNECTION_CLOSED|ECONNRESET|ECONNREFUSED|EPIPE|ERR_EMPTY_RESPONSE|ERR_SOCKET_NOT_CONNECTED|ERR_PROXY_CONNECTION_FAILED|ERR_TUNNEL_CONNECTION_FAILED|ERR_SSL_|ERR_CERT_|EPROTO|TLS|HTTP 403|statusCode=403|rate limit|HTTP 429|statusCode=429|HTTP 50[0234]|statusCode=50[0234]/i.test(combined);
}

/**
 * Convert raw electron-updater / network / OS errors into concise, single-line Chinese messages for UI.
 * Full raw details are always preserved in updater.log.
 * @param {unknown} err
 * @param {UpdateSource | EffectiveUpdateSource} [source]
 * @returns {string}
 */
function formatUpdaterError(err, source) {
  const obj = /** @type {any} */ (err);
  const code = String((obj && obj.code) || "");
  const raw = err instanceof Error ? (err.message || String(err)) : String(err || "未知错误");
  const firstLine = raw.split(/\r?\n/).map(s => s.trim()).find(Boolean) || "未知错误";
  const combined = `${code} ${raw}`;
  const sourceLabel = source === "mirror"
    ? "国内镜像源"
    : (source === "auto" ? "GitHub 及国内镜像源" : "GitHub");

  if (/ERR_CONNECTION_TIMED_OUT|ETIMEDOUT|ERR_TIMED_OUT|请求超时|AbortError|TimeoutError|ERR_UPDATER_PROBE_TIMEOUT/i.test(combined)) {
    return `连接 ${sourceLabel} 超时，请检查网络或代理设置后重试`;
  }
  if (/ERR_NAME_NOT_RESOLVED|ENOTFOUND|ERR_INTERNET_DISCONNECTED|ERR_ADDRESS_UNREACHABLE|EAI_AGAIN/i.test(combined)) {
    return `无法连接 ${sourceLabel}，请检查网络连接或系统代理`;
  }
  if (/ERR_PROXY_CONNECTION_FAILED|ERR_TUNNEL_CONNECTION_FAILED/i.test(combined)) {
    return "系统代理连接失败，请检查代理配置后重试";
  }
  if (/ERR_CONNECTION_RESET|ERR_CONNECTION_REFUSED|ERR_CONNECTION_CLOSED|ECONNRESET|ECONNREFUSED|EPIPE|ERR_EMPTY_RESPONSE/i.test(combined)) {
    return `与 ${sourceLabel} 的连接被中断，请稍后重试`;
  }
  if (/ERR_CHECKSUM_MISMATCH|sha512 checksum mismatch/i.test(combined)) {
    return "安装包 SHA-512 校验失败，已自动清理损坏文件，请重试或改用浏览器下载";
  }
  if (/ERR_UPDATER_INVALID_SIGNATURE|not signed by the application owner/i.test(combined)) {
    return "安装包签名校验未通过，请前往下载页手动安装";
  }
  if (/ERR_UPDATER_LATEST_VERSION_NOT_FOUND|ERR_UPDATER_NO_PUBLISHED_VERSIONS/i.test(combined)) {
    return `未获取到 ${sourceLabel} 发布版本信息，请稍后重试`;
  }
  if (/ERR_UPDATER_WEB_INSTALLER_DISABLED/i.test(combined)) {
    return "不支持在线引导安装器，请改用浏览器下载完整安装包";
  }
  if (/ENOSPC/i.test(combined)) {
    return "磁盘空间不足，请清理空间后重试更新";
  }
  if (/EACCES|EPERM|EBUSY/i.test(combined)) {
    return "安装包被系统或安全软件拦截/占用，请重试或改用浏览器下载";
  }
  if (/HTTP 403|statusCode=403|rate limit/i.test(combined)) {
    return `${source === "mirror" ? "国内镜像源" : "GitHub"} 请求次数受限（403），请稍后再试或前往下载页手动查看`;
  }
  if (/HTTP 429|statusCode=429/i.test(combined)) {
    return `${sourceLabel} 请求过于频繁（429），请稍后再试`;
  }
  if (/HTTP 404|statusCode=404/i.test(combined)) {
    return "未找到对应的发布页面或安装包（404）";
  }
  const cleaned = firstLine.replace(/\s+at\s+\S+.*$/, "").trim() || "更新失败，请查看 updater.log";
  return cleaned.length > 160 ? `${cleaned.slice(0, 159)}…` : cleaned;
}

/**
 * @param {object} deps
 * @param {Pick<import("electron").App, "getVersion">} deps.app
 * @param {NeosRuntime} [deps.runtime]
 * @param {() => string} [deps.currentVersion]
 * @param {() => void} [deps.restart]
 * @param {typeof import("fs")} deps.fs
 * @param {typeof import("path")} deps.path
 * @param {typeof import("https")} deps.https
 * @param {{ fetch?: typeof fetch } | null | undefined} [deps.net]
 * @param {Pick<NodeJS.Process, "arch"> & { env?: NodeJS.ProcessEnv, resourcesPath?: string }} deps.processObj
 * @param {boolean} deps.WINDOWS
 * @param {boolean} deps.MAC
 * @param {boolean} deps.PACKAGED
 * @param {boolean} deps.FAKE
 * @param {string | null} deps.SHOTS
 * @param {() => string} deps.dataDir
 * @param {() => boolean} deps.isFirmwareLockActive
 * @param {() => boolean} [deps.isFirmwareBusy]
 * @param {(opts?: { force?: boolean }) => Promise<void>} deps.stopService
 * @param {() => import("electron").BrowserWindow | null} deps.getWindow
 * @param {(val: boolean) => void} deps.setQuitting
 * @param {(val: boolean) => void} [deps.setInstallingUpdate]
 * @param {() => UpdateChannel} [deps.getUpdateChannel]
 * @param {() => UpdateSource} [deps.getUpdateSource]
 * @param {string} [deps.mirrorHost]
 * @param {number} [deps.autoGithubTimeoutMs]
 * @param {((timeoutMs: number) => Promise<boolean>) | undefined} [deps.probeGitHub]
 * @param {(info: UpdateInfo | null) => void} [deps.onUpdateStatusChange]
 * @param {(prog: UpdateProgress) => void} [deps.onUpdateProgressChange]
 * @param {(err: unknown) => void} [deps.onInstallFailed]
 * @param {((url: string, timeoutMs?: number, redirects?: number) => Promise<any>) | undefined} [deps.callFetchJsonHttps]
 * @param {(() => { autoUpdater: any, CancellationToken: new () => { cancel: () => void, cancelled?: boolean } }) | undefined} [deps.loadAutoUpdater]
 */
function createUpdater(deps) {
  const {
    app, fs, path, https, net, processObj,
    WINDOWS, MAC, PACKAGED, FAKE, SHOTS, dataDir, isFirmwareLockActive, isFirmwareBusy, stopService,
    getWindow, setQuitting, setInstallingUpdate, getUpdateChannel, getUpdateSource,
    onUpdateStatusChange, onUpdateProgressChange,
    onInstallFailed, callFetchJsonHttps, loadAutoUpdater,
  } = deps;
  const os = require("os");
  const currentVersion = deps.currentVersion || (() => app.getVersion());
  const store = PACKAGED && !FAKE && !SHOTS ? deps.runtime?.store : null;
  // A plan only belongs to the checked release object, never to a renderer-supplied URL.
  const plans = new WeakMap();
  const mirrorHost = resolveMirrorHost(deps.mirrorHost, processObj && processObj.env);
  const MIRROR_PAGE = `https://${mirrorHost}/`;
  const autoGithubTimeoutMs = (typeof deps.autoGithubTimeoutMs === "number" && deps.autoGithubTimeoutMs > 0)
    ? deps.autoGithubTimeoutMs
    : AUTO_GITHUB_TIMEOUT_MS;

  /** @type {UpdateInfo | null} */
  let updateCache = null;
  /** @type {Promise<UpdateInfo> | null} */
  let inFlightCheck = null;
  /** @type {UpdateChannel | null} */
  let inFlightChannel = null;
  /** @type {UpdateSource | null} */
  let inFlightSource = null;
  let inFlightSeq = 0;
  let checkSeq = 0;
  /** @type {any} */
  let configuredUpdater = null;
  /** @type {string | null} */
  let configuredFeedKey = null;
  /** @type {(new () => { cancel: () => void, cancelled?: boolean }) | null} */
  let CancellationTokenCtor = null;
  /** @type {{ cancel: () => void, cancelled?: boolean } | null} */
  let activeCancellationToken = null;
  let installHandoffActive = false;
  let installRecovered = false;
  /** @type {UpdateProgress} */
  const updateJob = {
    active: false,
    state: "idle",
    version: null,
    assetName: null,
    percent: 0,
    transferred: 0,
    total: 0,
    bytesPerSecond: 0,
    message: "",
  };

  const CACHE_TTL_MS = 10 * 60 * 1000;

  /** @param {unknown} [override] @returns {UpdateChannel} */
  function activeChannel(override) {
    if (override === "stable" || override === "beta") return override;
    if (typeof getUpdateChannel === "function") {
      return resolveUpdateChannel(getUpdateChannel(), currentVersion());
    }
    return resolveUpdateChannel(null, currentVersion());
  }

  /** @param {unknown} [override] @returns {UpdateSource} */
  function activeSource(override) {
    if (override === "auto" || override === "mirror" || override === "github") return override;
    if (typeof getUpdateSource === "function") {
      return resolveUpdateSource(getUpdateSource());
    }
    return "auto";
  }

  /** @param {unknown} rawUrl */
  function canonicalUrlForUpdater(rawUrl) {
    return canonicalReleaseUrl(rawUrl, mirrorHost);
  }

  /**
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {string | null} [tag]
   */
  function buildReleasePageUrl(effectiveSource, tag) {
    if (effectiveSource === "mirror") {
      return tag ? `https://${mirrorHost}/?tag=${encodeURIComponent(tag)}` : MIRROR_PAGE;
    }
    return tag
      ? (canonicalUrlForUpdater(`https://github.com/${REPO_SLUG}/releases/tag/${encodeURIComponent(tag)}`) || RELEASES_PAGE)
      : RELEASES_PAGE;
  }

  /**
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {string} tag
   */
  function buildReleaseDownloadBaseUrl(effectiveSource, tag) {
    const host = effectiveSource === "mirror" ? mirrorHost : "github.com";
    return canonicalUrlForUpdater(
      `https://${host}/${REPO_SLUG}/releases/download/${encodeURIComponent(tag)}`,
    );
  }

  /**
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {string} tag
   * @param {string} assetName
   */
  function buildAssetDownloadUrl(effectiveSource, tag, assetName) {
    const host = effectiveSource === "mirror" ? mirrorHost : "github.com";
    return canonicalUrlForUpdater(
      `https://${host}/${REPO_SLUG}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(assetName)}`,
    );
  }

  /** @param {{ notify?: boolean }} [opts] */
  function invalidateUpdateCache({ notify = true } = {}) {
    checkSeq += 1;
    updateCache = null;
    inFlightCheck = null;
    inFlightChannel = null;
    inFlightSource = null;
    inFlightSeq = 0;
    if (notify && onUpdateStatusChange) {
      try { onUpdateStatusChange(null); } catch { /* ignore */ }
    }
  }

  function checkFirmwareBusy() {
    return !!(isFirmwareLockActive() || (isFirmwareBusy && isFirmwareBusy()));
  }

  /** @returns {UpdateProgress} */
  function snapshotUpdateJob() {
    return { ...updateJob };
  }

  /** @param {Partial<UpdateProgress>} patch */
  function emitUpdateProgress(patch) {
    Object.assign(updateJob, patch);
    const snap = snapshotUpdateJob();
    if (onUpdateProgressChange) {
      try { onUpdateProgressChange(snap); } catch { /* ignore */ }
    }
    const win = getWindow();
    if (win && !win.isDestroyed()) win.webContents.send("update-progress", snap);
  }

  /** @param {UpdateInfo} info */
  function publishUpdateStatus(info) {
    if (onUpdateStatusChange) {
      try { onUpdateStatusChange(info); } catch { /* ignore */ }
    }
    const win = getWindow();
    if (win && !win.isDestroyed()) win.webContents.send("update-status", info);
  }

  /** @param {string} level @param {unknown} message */
  function appendUpdaterLog(level, message) {
    try {
      fs.mkdirSync(dataDir(), { recursive: true });
      const logPath = path.join(dataDir(), "updater.log");
      try {
        const st = fs.statSync(logPath);
        if (st.size > 2 * 1024 * 1024) {
          const tail = fs.readFileSync(logPath).subarray(st.size - 1024 * 1024);
          const nl = tail.indexOf(0x0a);
          fs.writeFileSync(logPath, nl >= 0 ? tail.subarray(nl + 1) : tail);
        }
      } catch { /* ignore stat/trim failure */ }
      const stamp = new Date().toISOString().replace("T", " ").slice(0, 19);
      const text = message instanceof Error ? (message.stack || message.message) : String(message ?? "");
      fs.appendFileSync(logPath, `[${stamp}] [${level}] ${text}\n`, "utf8");
    } catch { /* ignore log write errors */ }
  }

  const updaterLogger = {
    info: (/** @type {unknown} */ msg) => appendUpdaterLog("INFO", msg),
    warn: (/** @type {unknown} */ msg) => appendUpdaterLog("WARN", msg),
    error: (/** @type {unknown} */ msg) => appendUpdaterLog("ERROR", msg),
    debug: (/** @type {unknown} */ msg) => appendUpdaterLog("DEBUG", msg),
  };

  function previewCacheDirs() {
    const dirs = new Set();
    dirs.add(path.join(dataDir(), "previews"));
    const env = (processObj && processObj.env) || process.env;
    if (!env.NEOS75_HOME) {
      if (MAC) {
        dirs.add(path.join(os.homedir(), "Library", "Caches", "neos75screen", "previews"));
      } else if (WINDOWS) {
        const local = env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
        dirs.add(path.join(local, "neos75screen", "previews"));
      } else {
        dirs.add(path.join(os.homedir(), ".cache", "neos75screen", "previews"));
      }
    }
    return [...dirs];
  }

  function clearPreviewCache() {
    for (const dir of previewCacheDirs()) {
      try {
        if (!fs.existsSync(dir)) continue;
        for (const name of fs.readdirSync(dir)) {
          if (name.endsWith(".png")) {
            try { fs.unlinkSync(path.join(dir, name)); } catch { /* ignore */ }
          }
        }
      } catch { /* ignore */ }
    }
  }

  function updaterCacheDir() {
    if (!WINDOWS) return null;
    const env = (processObj && processObj.env) || process.env;
    const local = env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
    let dirName = "neos75-screen-app-updater";
    try {
      const ymlPath = path.join((processObj && processObj.resourcesPath) || "", "app-update.yml");
      if (fs.existsSync(ymlPath)) {
        const m = fs.readFileSync(ymlPath, "utf8").match(/^\s*updaterCacheDirName\s*:\s*([^\r\n#]+)/m);
        const clean = m ? m[1].trim().replace(/^["']|["']$/g, "") : "";
        if (clean && path.basename(clean) === clean) dirName = clean;
      }
    } catch { /* fallback to default */ }
    return path.join(local, dirName);
  }

  /**
   * Drop electron-updater's redundant `pending/` installer copy once that version is installed,
   * keeping parent `installer.exe` + `current.blockmap` intact for future differential updates.
   * @param {{ justUpdated?: boolean }} [opts]
   */
  async function cleanupPendingUpdateCache({ justUpdated = false } = {}) {
    if (!isElectronUpdaterSupported() || updateJob.active) return false;
    const cacheDir = updaterCacheDir();
    if (!cacheDir) return false;
    const pendingDir = path.join(cacheDir, "pending");
    if (!fs.existsSync(pendingDir)) return false;
    let shouldClean = !!justUpdated;
    if (!shouldClean) {
      try {
        const info = JSON.parse(fs.readFileSync(path.join(pendingDir, "update-info.json"), "utf8"));
        const pendingVer = extractVersionFromInstallerName(info.fileName);
        const cmp = pendingVer ? compareSemver(pendingVer, currentVersion()) : null;
        if (cmp !== null && cmp <= 0) shouldClean = true;
      } catch { /* leave untouched if unreadable */ }
    }
    if (!shouldClean || updateJob.active) return false;
    try {
      await fs.promises.rm(pendingDir, { recursive: true, force: true, maxRetries: 8, retryDelay: 500 });
      appendUpdaterLog("INFO", `cleaned redundant pending update cache: ${pendingDir}`);
      return true;
    } catch (e) {
      appendUpdaterLog("WARN", `failed to clean pending update cache: ${e instanceof Error ? e.message : String(e)}`);
      return false;
    }
  }

  function isElectronUpdaterSupported() {
    // Windows NSIS uses electron-updater natively (SHA-512 + .blockmap delta + silent NSIS relaunch).
    // Full macOS replacements use browser downloads. Signed modules use a separate path.
    return WINDOWS && PACKAGED && !FAKE && !SHOTS;
  }

  function getElectronUpdater() {
    if (!isElectronUpdaterSupported()) return null;
    if (configuredUpdater) return configuredUpdater;
    const loader = loadAutoUpdater || (() => {
      const mod = require("electron-updater");
      return { autoUpdater: mod.autoUpdater, CancellationToken: mod.CancellationToken };
    });
    const loaded = loader();
    if (!loaded || !loaded.autoUpdater) return null;
    const au = loaded.autoUpdater;
    CancellationTokenCtor = loaded.CancellationToken || null;
    au.autoDownload = false;
    au.autoInstallOnAppQuit = false;
    au.autoRunAppAfterInstall = true;
    au.disableWebInstaller = true;
    au.allowPrerelease = activeChannel() === "beta";
    au.allowDowngrade = false;
    au.logger = updaterLogger;

    let lastEmit = 0;
    au.on("download-progress", (/** @type {any} */ p) => {
      if (!updateJob.active || updateJob.state === "installing") return;
      const now = Date.now();
      const total = Number(p && p.total) || updateJob.total || 0;
      const transferred = Number(p && p.transferred) || 0;
      const rawPct = Number(p && p.percent);
      const pct = Number.isFinite(rawPct)
        ? Math.max(0, Math.min(99, Math.round(rawPct)))
        : (total > 0 ? Math.min(99, Math.round((transferred / total) * 100)) : 0);
      if (now - lastEmit < 100 && pct < 99) return;
      lastEmit = now;
      emitUpdateProgress({
        active: true,
        state: "downloading",
        percent: pct,
        transferred,
        total,
        bytesPerSecond: Number(p && p.bytesPerSecond) || 0,
        message: `正在下载 v${updateJob.version || ""}…`,
      });
    });
    au.on("update-downloaded", () => {
      if (!updateJob.active) return;
      emitUpdateProgress({
        active: true,
        state: "verifying",
        percent: 100,
        bytesPerSecond: 0,
        message: "安装包 SHA-512 校验通过，准备升级并重启…",
      });
    });
    au.on("error", (/** @type {any} */ err) => {
      appendUpdaterLog("ERROR", err);
      if (installHandoffActive) {
        installHandoffActive = false;
        if (setInstallingUpdate) setInstallingUpdate(false);
        setQuitting(false);
        const msg = formatUpdaterError(err);
        emitUpdateProgress({
          active: false,
          state: "error",
          bytesPerSecond: 0,
          message: `启动安装程序失败：${msg}`,
        });
        if (onInstallFailed && !installRecovered) {
          installRecovered = true;
          try { onInstallFailed(err); } catch { /* ignore */ }
        }
      }
    });

    configuredUpdater = au;
    return au;
  }

  /**
   * @param {string} url
   * @param {number} [timeoutMs]
   * @param {number} [redirects]
   * @returns {Promise<any>}
   */
  async function fetchJsonViaElectronNet(url, timeoutMs = DEFAULT_FETCH_TIMEOUT_MS, redirects = 3) {
    if (!net || typeof net.fetch !== "function") {
      return fetchJsonViaNodeHttps(url, timeoutMs, redirects);
    }
    if (!isAllowedGitHubUrl(url, ["api.github.com", "github.com", mirrorHost])) {
      throw new Error("不支持的更新地址");
    }
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const res = await net.fetch(url, {
        redirect: "manual",
        signal: ctrl.signal,
        headers: {
          "User-Agent": `Neos75Screen/${currentVersion()}`,
          Accept: "application/vnd.github+json",
        },
      });
      const status = res.status || 0;
      const loc = res.headers.get("location");
      if (status >= 300 && status < 400 && loc && redirects > 0) {
        let nextUrl;
        try { nextUrl = new URL(loc, url).href; } catch { throw new Error("无效的重定向地址"); }
        return fetchJsonViaElectronNet(nextUrl, timeoutMs, redirects - 1);
      }
      if (status < 200 || status >= 300) {
        throw new Error(`HTTP ${status}`);
      }
      const text = await res.text();
      if (Buffer.byteLength(text, "utf8") > 1024 * 1024) {
        throw new Error("响应体过大");
      }
      return JSON.parse(text);
    } catch (e) {
      if (e && typeof e === "object" && "name" in e && e.name === "AbortError") {
        throw new Error("请求超时");
      }
      throw e;
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * @param {string} url
   * @param {number} [timeoutMs]
   * @param {number} [redirects]
   * @returns {Promise<any>}
   */
  function fetchJsonViaNodeHttps(url, timeoutMs = DEFAULT_FETCH_TIMEOUT_MS, redirects = 3) {
    return new Promise((resolve, reject) => {
      if (!isAllowedGitHubUrl(url, ["api.github.com", "github.com", mirrorHost])) {
        reject(new Error("不支持的更新地址"));
        return;
      }
      const req = https.get(url, {
        timeout: timeoutMs,
        headers: {
          "User-Agent": `Neos75Screen/${currentVersion()}`,
          Accept: "application/vnd.github+json",
        },
      }, res => {
        if ((res.statusCode || 0) >= 300 && (res.statusCode || 0) < 400 && res.headers.location && redirects > 0) {
          let nextUrl;
          try { nextUrl = new URL(res.headers.location, url).href; } catch {
            res.resume();
            reject(new Error("无效的重定向地址"));
            return;
          }
          res.resume();
          resolve(fetchJsonViaNodeHttps(nextUrl, timeoutMs, redirects - 1));
          return;
        }
        /** @type {Buffer[]} */
        const chunks = [];
        let total = 0;
        const MAX_BYTES = 1024 * 1024;
        res.on("data", chunk => {
          total += chunk.length;
          if (total > MAX_BYTES) {
            req.destroy(new Error("响应体过大"));
            return;
          }
          chunks.push(chunk);
        });
        res.on("error", reject);
        res.on("end", () => {
          if ((res.statusCode || 0) < 200 || (res.statusCode || 0) >= 300) {
            reject(new Error(`HTTP ${res.statusCode}`));
            return;
          }
          try { resolve(JSON.parse(Buffer.concat(chunks).toString("utf8"))); } catch (e) { reject(e); }
        });
      });
      req.on("error", reject);
      req.on("timeout", () => req.destroy(new Error("请求超时")));
    });
  }

  /**
   * @param {string} url
   * @param {number} [timeoutMs]
   * @param {number} [redirects]
   */
  function fetchJsonHttps(url, timeoutMs = DEFAULT_FETCH_TIMEOUT_MS, redirects = 3) {
    if (net && typeof net.fetch === "function") {
      return fetchJsonViaElectronNet(url, timeoutMs, redirects);
    }
    return fetchJsonViaNodeHttps(url, timeoutMs, redirects);
  }

  /**
   * Fast, abortable reachability probe before running electron-updater against GitHub in "auto" mode.
   * Avoids leaving electron-updater's internal checkForUpdatesPromise hung on blackholed TCP packets.
   * @param {number} timeoutMs
   * @returns {Promise<boolean>}
   */
  async function probeGitHubForAuto(timeoutMs) {
    if (typeof deps.probeGitHub === "function") {
      return deps.probeGitHub(timeoutMs);
    }
    if (!net || typeof net.fetch !== "function") {
      return true;
    }
    const probeUrl = `https://github.com/${REPO_SLUG}/releases/latest`;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const res = await net.fetch(probeUrl, {
        method: "HEAD",
        redirect: "manual",
        signal: ctrl.signal,
        headers: { "User-Agent": `Neos75Screen/${currentVersion()}` },
      });
      const status = res.status || 0;
      if (status === 403 || status === 429 || status >= 500) {
        appendUpdaterLog("WARN", `GitHub reachability probe returned HTTP ${status}; switching to mirror (${mirrorHost})`);
        return false;
      }
      return true;
    } catch (e) {
      const err = /** @type {any} */ (e);
      const msg = err instanceof Error ? err.message : String(err || "");
      if (/ERR_INTERNET_DISCONNECTED/i.test(`${err && err.code ? err.code : ""} ${msg}`)) {
        throw err;
      }
      if ((err && err.name === "AbortError") || isFallbackEligibleError(err)) {
        appendUpdaterLog("WARN", `GitHub reachability probe failed (${err && err.name === "AbortError" ? `timeout ${timeoutMs}ms` : msg}); switching to mirror (${mirrorHost})`);
        return false;
      }
      return true;
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Point electron-updater at GitHub official or the Cloudflare Worker mirror (GitHub provider).
   * Keeps default app-update.yml untouched until mirror or a release-pinned generic feed is used.
   * @param {any} au
   * @param {EffectiveUpdateSource} effectiveSource
   */
  function applyGitHubFeedForSource(au, effectiveSource) {
    const key = `github:${effectiveSource}`;
    if (!au || typeof au.setFeedURL !== "function") {
      configuredFeedKey = key;
      return;
    }
    if (effectiveSource === "mirror") {
      if (configuredFeedKey !== key) {
        au.setFeedURL({
          provider: "github",
          owner: REPO_OWNER,
          repo: REPO_NAME,
          host: mirrorHost,
          protocol: "https",
          releaseType: "release",
        });
        configuredFeedKey = key;
      }
    } else if (configuredFeedKey !== null && configuredFeedKey !== key) {
      au.setFeedURL({
        provider: "github",
        owner: REPO_OWNER,
        repo: REPO_NAME,
        releaseType: "release",
      });
      configuredFeedKey = key;
    }
  }

  /**
   * Point electron-updater at a specific release tag's download directory via GenericProvider
   * so beta-channel updates always follow strict SemVer precedence rather than GitHub Atom order.
   * @param {any} au
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {string} tag
   * @param {string} feedUrl
   * @param {string | null} manifestChannel
   */
  function applyGenericReleaseFeed(au, effectiveSource, tag, feedUrl, manifestChannel) {
    const key = `generic:${effectiveSource}:${tag}:${manifestChannel || "latest"}`;
    if (!au || typeof au.setFeedURL !== "function") {
      configuredFeedKey = key;
      return;
    }
    if (configuredFeedKey !== key) {
      /** @type {Record<string, unknown>} */
      const opts = {
        provider: "generic",
        url: feedUrl,
        useMultipleRangeRequest: false,
      };
      if (manifestChannel) opts.channel = manifestChannel;
      au.setFeedURL(opts);
      configuredFeedKey = key;
    }
  }

  /**
   * Fetch the highest valid SemVer non-draft release for the current OS (`MAC` vs Windows) and channel:
   * - stable: highest SemVer stable release that contains installers for this OS
   * - beta: highest SemVer release (stable or prerelease) that contains installers for this OS
   * Releases published exclusively for the other OS are ignored so Windows and macOS can ship independently.
   * @param {UpdateChannel} channel
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {number} [timeoutMs]
   * @returns {Promise<{ release: any | null, hasAnyRelease: boolean }>}
   */
  async function fetchReleaseForChannel(channel, effectiveSource, timeoutMs = DEFAULT_FETCH_TIMEOUT_MS) {
    const fetcher = callFetchJsonHttps || fetchJsonHttps;
    const apiBase = effectiveSource === "mirror"
      ? `https://${mirrorHost}/api/v3/repos/${REPO_SLUG}/releases`
      : `https://api.github.com/repos/${REPO_SLUG}/releases`;
    const stableOnly = channel === "stable";
    const PER_PAGE = 20;
    const MAX_PAGES = 3;
    let hasAnyRelease = false;

    for (let page = 1; page <= MAX_PAGES; page += 1) {
      const query = page === 1 ? `per_page=${PER_PAGE}` : `per_page=${PER_PAGE}&page=${page}`;
      const list = await fetcher(`${apiBase}?${query}`, timeoutMs);
      if (!Array.isArray(list)) throw new Error("远端发布列表格式无效");
      if (!hasAnyRelease && selectLatestReleaseFromList(list, { stableOnly })) {
        hasAnyRelease = true;
      }
      const match = selectLatestReleaseFromList(list, { stableOnly, mac: MAC });
      if (match) {
        return { release: match, hasAnyRelease: true };
      }
      if (list.length < PER_PAGE) break;
    }

    if (!hasAnyRelease) {
      const err = Object.assign(
        new Error(stableOnly ? "未获取到有效的正式版本信息" : "未找到可用的发布版本"),
        { code: "ERR_UPDATER_NO_PUBLISHED_VERSIONS" },
      );
      throw err;
    }
    return { release: null, hasAnyRelease: true };
  }

  /**
   * Clean "up to date" snapshot when published releases exist only for the other platform.
   * @param {string} current
   * @param {UpdateChannel} channel
   * @param {UpdateSource} sourcePref
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {"electron-updater" | "github-api"} engine
   * @returns {UpdateInfo}
   */
  function buildUpToDateInfo(current, channel, sourcePref, effectiveSource, engine) {
    const currentIsPrerelease = isPrereleaseVersion(current);
    return {
      current,
      currentIsPrerelease,
      arch: normalizeArch(processObj && processObj.arch),
      latest: current,
      channel,
      source: sourcePref,
      resolvedSource: effectiveSource,
      isPrerelease: currentIsPrerelease,
      aheadOfStable: false,
      assetMissingForArch: false,
      hasUpdate: false,
      canAutoUpdate: false,
      autoUpdateKind: null,
      engine,
      releaseUrl: buildReleasePageUrl(effectiveSource, null),
      downloadUrl: null,
      assetName: null,
      assetSize: null,
      publishedAt: null,
      notes: "",
      checkedAt: Date.now(),
      error: null,
    };
  }

  /**
   * @param {any} rel
   * @param {string} current
   * @param {UpdateChannel} channel
   * @param {UpdateSource} sourcePref
   * @param {EffectiveUpdateSource} effectiveSource
   * @returns {UpdateInfo}
   */
  function buildUpdateInfoFromRelease(rel, current, channel, sourcePref, effectiveSource) {
    const rawTag = typeof rel.tag_name === "string" ? rel.tag_name.trim() : "";
    const parsedLatest = parseSemver(rawTag);
    if (!parsedLatest) throw new Error("远端发布版本号格式无效");
    const cmp = compareSemver(rawTag, current);
    if (cmp === null) throw new Error("本机或远端版本号格式无效");
    const latest = rawTag.replace(/^v/i, "");
    const isPrerelease = Boolean(rel.prerelease) || parsedLatest.pre.length > 0;
    const currentIsPrerelease = isPrereleaseVersion(current);
    /** @type {any[]} */
    const assets = Array.isArray(rel.assets) ? rel.assets : [];
    const rawBody = typeof rel.body === "string" ? rel.body : "";
    const arch = normalizeArch(processObj && processObj.arch);
    const wanted = selectAssetForPlatformArch(assets, latest, { mac: MAC, arch });
    const releaseUrl = effectiveSource === "mirror"
      ? buildReleasePageUrl("mirror", rawTag)
      : (canonicalUrlForUpdater(rel.html_url) || buildReleasePageUrl("github", rawTag));
    const downloadUrl = wanted
      ? (effectiveSource === "mirror"
        ? buildAssetDownloadUrl("mirror", rawTag, wanted.name)
        : canonicalUrlForUpdater(wanted.browser_download_url))
      : null;
    const assetSize = wanted && Number.isFinite(wanted.size) && wanted.size > 0 ? wanted.size : null;
    const versionEligible = cmp > 0 && !(channel === "stable" && isPrerelease);
    const assetMissingForArch = versionEligible && assets.length > 0 && !downloadUrl;
    const hasUpdate = versionEligible && !assetMissingForArch;
    const aheadOfStable = currentIsPrerelease && channel === "stable" && !isPrerelease && cmp < 0;
    return {
      current,
      currentIsPrerelease,
      arch,
      latest,
      channel,
      source: sourcePref,
      resolvedSource: effectiveSource,
      isPrerelease,
      aheadOfStable,
      assetMissingForArch,
      hasUpdate,
      canAutoUpdate: false,
      autoUpdateKind: null,
      engine: "github-api",
      releaseUrl,
      downloadUrl,
      assetName: wanted && downloadUrl ? wanted.name : null,
      assetSize,
      publishedAt: rel.published_at || null,
      notes: normalizeReleaseNotes(rawBody),
      checkedAt: Date.now(),
      error: null,
    };
  }

  /**
   * @param {string} current
   * @param {UpdateChannel} channel
   * @param {UpdateSource} sourcePref
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {number} [timeoutMs]
   * @returns {Promise<UpdateInfo>}
   */
  async function checkViaGitHubApi(current, channel, sourcePref, effectiveSource, timeoutMs = DEFAULT_FETCH_TIMEOUT_MS) {
    const { release } = await fetchReleaseForChannel(channel, effectiveSource, timeoutMs);
    if (!release) {
      return buildUpToDateInfo(current, channel, sourcePref, effectiveSource, "github-api");
    }
    return buildUpdateInfoFromRelease(release, current, channel, sourcePref, effectiveSource);
  }

  /**
   * Resolve the latest Windows release for `channel` from the platform-filtered Releases list,
   * then point electron-updater's GenericProvider directly at that tag's download directory.
   * Used for beta (strict SemVer across prereleases & hotfixes) and as the stable fallback whenever
   * GitHub's global Latest release belongs only to macOS (lacking Windows latest.yml) or is legacy.
   * @param {string} current
   * @param {any} au
   * @param {UpdateChannel} channel
   * @param {UpdateSource} sourcePref
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {number} [timeoutMs]
   * @returns {Promise<UpdateInfo>}
   */
  async function checkPinnedReleaseViaElectronUpdater(
    current,
    au,
    channel,
    sourcePref,
    effectiveSource,
    timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
  ) {
    const { release: rel } = await fetchReleaseForChannel(channel, effectiveSource, timeoutMs);
    if (!rel) {
      return buildUpToDateInfo(current, channel, sourcePref, effectiveSource, "electron-updater");
    }
    const apiInfo = buildUpdateInfoFromRelease(rel, current, channel, sourcePref, effectiveSource);
    if (!apiInfo.hasUpdate) {
      return {
        ...apiInfo,
        engine: "electron-updater",
      };
    }
    const rawTag = typeof rel.tag_name === "string" ? rel.tag_name.trim() : `v${apiInfo.latest}`;
    const parsedLatest = parseSemver(rawTag);
    if (!parsedLatest) throw new Error("远端发布版本号格式无效");
    const { available, manifestChannel } = resolveManifestChannelForRelease(rel, parsedLatest);
    if (!available) {
      appendUpdaterLog(
        "WARN",
        `release ${rawTag} missing electron-updater manifest; falling back to ${effectiveSource} Releases API [channel=${channel}]`,
      );
      return apiInfo;
    }
    const feedUrl = buildReleaseDownloadBaseUrl(effectiveSource, rawTag);
    if (!feedUrl) throw new Error("远端发布下载地址无效");
    applyGenericReleaseFeed(au, effectiveSource, rawTag, feedUrl, manifestChannel);
    au.allowPrerelease = channel === "beta";
    au.allowDowngrade = false;
    /** @type {any} */
    let checkRes;
    try {
      checkRes = await au.checkForUpdates();
    } catch (err) {
      if (isMetadataFallbackError(err)) {
        appendUpdaterLog(
          "WARN",
          `electron-updater metadata unavailable for ${rawTag} (${/** @type {any} */ (err)?.code || "fallback"}); falling back to ${effectiveSource} Releases API [channel=${channel}]`,
        );
        return apiInfo;
      }
      throw err;
    }
    const info = checkRes && checkRes.updateInfo;
    if (!info || typeof info.version !== "string") {
      throw new Error("未获取到有效的更新清单（latest.yml）");
    }
    const latest = info.version.trim().replace(/^v/i, "");
    const cmp = compareSemver(latest, current);
    if (cmp === null) throw new Error("本机或远端版本号格式无效");
    if (apiInfo.latest && compareSemver(latest, apiInfo.latest) !== 0) {
      appendUpdaterLog(
        "WARN",
        `manifest version ${latest} does not match selected release tag ${rawTag}; falling back to ${effectiveSource} Releases API [channel=${channel}]`,
      );
      return apiInfo;
    }
    const isPrerelease = Boolean(rel.prerelease) || isPrereleaseVersion(latest);
    const currentIsPrerelease = isPrereleaseVersion(current);
    const arch = normalizeArch(processObj && processObj.arch);
    const files = Array.isArray(info.files) ? info.files : [];
    const exeFile = selectManifestExeForArch(files, info.path, arch);
    const versionEligible = cmp > 0 && (checkRes.isUpdateAvailable !== false) && !(channel === "stable" && isPrerelease);
    const assetMissingForArch = versionEligible && !exeFile;
    const hasUpdate = versionEligible && !assetMissingForArch;
    const assetName = exeFile ? path.basename(exeFile.url) : null;
    const assetSize = (exeFile && typeof exeFile.size === "number" && Number.isFinite(exeFile.size) && exeFile.size > 0)
      ? exeFile.size
      : (exeFile ? apiInfo.assetSize : null);
    const downloadUrl = assetName ? buildAssetDownloadUrl(effectiveSource, rawTag, assetName) : null;
    return {
      current,
      currentIsPrerelease,
      arch,
      latest,
      channel,
      source: sourcePref,
      resolvedSource: effectiveSource,
      isPrerelease,
      aheadOfStable: false,
      assetMissingForArch,
      hasUpdate,
      canAutoUpdate: hasUpdate,
      autoUpdateKind: hasUpdate ? "electron-updater" : null,
      engine: "electron-updater",
      releaseUrl: apiInfo.releaseUrl,
      downloadUrl,
      assetName: downloadUrl ? assetName : null,
      assetSize,
      publishedAt: info.releaseDate || apiInfo.publishedAt || null,
      notes: normalizeReleaseNotes(info.releaseNotes || rel.body),
      checkedAt: Date.now(),
      error: null,
    };
  }

  /**
   * @param {string} current
   * @param {any} au
   * @param {UpdateChannel} channel
   * @param {UpdateSource} sourcePref
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {number} [timeoutMs]
   * @returns {Promise<UpdateInfo>}
   */
  async function checkViaElectronUpdater(
    current,
    au,
    channel,
    sourcePref,
    effectiveSource,
    timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
  ) {
    if (channel === "beta") {
      // GitHubProvider with allowPrerelease=true picks the first matching entry in releases.atom
      // (chronological order, max 10 items) and ignores SemVer precedence across hotfixes/prereleases.
      // Resolve the strict highest SemVer non-draft Windows release (stable or prerelease) via
      // Releases API first, then point electron-updater's GenericProvider at that tag's directory.
      return await checkPinnedReleaseViaElectronUpdater(current, au, channel, sourcePref, effectiveSource, timeoutMs);
    }

    // Stable channel fast-path: check GitHub's Latest stable release via GitHubProvider first
    // (zero REST API quota when the latest release includes Windows). If Latest belongs exclusively
    // to macOS (no latest.yml) or is a legacy release without metadata, fall back to platform-filtered
    // Releases list + GenericProvider so Windows stays completely unaffected by macOS-only releases.
    // Only toggle allowPrerelease and keep allowDowngrade=false; never mutate au.channel because
    // electron-updater's channel setter flips allowDowngrade=true and forbids resetting back to null.
    applyGitHubFeedForSource(au, effectiveSource);
    au.allowPrerelease = false;
    au.allowDowngrade = false;
    /** @type {any} */
    let checkRes;
    try {
      checkRes = await au.checkForUpdates();
    } catch (err) {
      if (isMetadataFallbackError(err)) {
        appendUpdaterLog(
          "WARN",
          `electron-updater metadata unavailable on latest release (${/** @type {any} */ (err)?.code || "fallback"}); resolving latest Windows stable release via ${effectiveSource} Releases API`,
        );
        return await checkPinnedReleaseViaElectronUpdater(current, au, "stable", sourcePref, effectiveSource, timeoutMs);
      }
      throw err;
    }
    const info = checkRes && checkRes.updateInfo;
    if (!info || typeof info.version !== "string") {
      throw new Error("未获取到有效的更新清单（latest.yml）");
    }
    const latest = info.version.trim().replace(/^v/i, "");
    const cmp = compareSemver(latest, current);
    if (cmp === null) throw new Error("本机或远端版本号格式无效");
    const isPrerelease = isPrereleaseVersion(latest);
    const currentIsPrerelease = isPrereleaseVersion(current);
    const arch = normalizeArch(processObj && processObj.arch);
    const files = Array.isArray(info.files) ? info.files : [];
    const exeFile = selectManifestExeForArch(files, info.path, arch);
    const versionEligible = cmp > 0 && (checkRes.isUpdateAvailable !== false) && !isPrerelease;
    const assetMissingForArch = versionEligible && !exeFile;
    const hasUpdate = versionEligible && !assetMissingForArch;
    const aheadOfStable = currentIsPrerelease && !isPrerelease && cmp < 0;
    const rawTag = typeof info.tag === "string" && info.tag.trim() ? info.tag.trim() : `v${latest}`;
    const assetName = exeFile ? path.basename(exeFile.url) : null;
    const assetSize = (exeFile && typeof exeFile.size === "number" && Number.isFinite(exeFile.size) && exeFile.size > 0) ? exeFile.size : null;
    const releaseUrl = buildReleasePageUrl(effectiveSource, rawTag);
    const downloadUrl = assetName ? buildAssetDownloadUrl(effectiveSource, rawTag, assetName) : null;
    return {
      current,
      currentIsPrerelease,
      arch,
      latest,
      channel,
      source: sourcePref,
      resolvedSource: effectiveSource,
      isPrerelease,
      aheadOfStable,
      assetMissingForArch,
      hasUpdate,
      canAutoUpdate: hasUpdate,
      autoUpdateKind: hasUpdate ? "electron-updater" : null,
      engine: "electron-updater",
      releaseUrl,
      downloadUrl,
      assetName: downloadUrl ? assetName : null,
      assetSize,
      publishedAt: info.releaseDate || null,
      notes: normalizeReleaseNotes(info.releaseNotes),
      checkedAt: Date.now(),
      error: null,
    };
  }

  /**
   * @param {string} current
   * @param {UpdateChannel} channel
   * @param {UpdateSource} sourcePref
   * @param {EffectiveUpdateSource} effectiveSource
   * @param {{ timeoutMs?: number }} [opts]
   * @returns {Promise<UpdateInfo>}
   */
  async function checkSingleSource(current, channel, sourcePref, effectiveSource, { timeoutMs = DEFAULT_FETCH_TIMEOUT_MS } = {}) {
    if (store && net?.fetch) {
      const { release } = await fetchReleaseForChannel(channel, effectiveSource, timeoutMs);
      if (!release) return buildUpToDateInfo(current, channel, sourcePref, effectiveSource, "github-api");
      const info = buildUpdateInfoFromRelease(release, current, channel, sourcePref, effectiveSource);
      try {
        const plan = await require("./modules").inspectRelease({
          info, release, store, fetcher: net.fetch.bind(net), timeout: timeoutMs,
          assetUrl: (tag, name) => buildAssetDownloadUrl(effectiveSource, tag, name),
        });
        if (plan) {
          plans.set(info, plan);
          info.autoUpdateKind = "modules";
          info.canAutoUpdate = true;
          info.assetSize = null;
          return info;
        }
      } catch (err) {
        if (isFallbackEligibleError(err)) throw err;
        appendUpdaterLog("WARN", "模块更新不可用 " + String(err));
        // Never silently downgrade a failed signature check to an unsigned automatic install.
        if (/** @type {any} */ (err)?.code !== "SHELL_INCOMPATIBLE") return info;
      }
      if (!WINDOWS || !info.hasUpdate) return info;
    }
    const au = getElectronUpdater();
    if (au) {
      try {
        return await checkViaElectronUpdater(current, au, channel, sourcePref, effectiveSource, timeoutMs);
      } catch (err) {
        if (isMetadataFallbackError(err)) {
          appendUpdaterLog("WARN", `electron-updater metadata unavailable (${/** @type {any} */ (err)?.code || "fallback"}); falling back to ${effectiveSource} Releases API [channel=${channel}]`);
          return await checkViaGitHubApi(current, channel, sourcePref, effectiveSource, timeoutMs);
        }
        throw err;
      }
    }
    return await checkViaGitHubApi(current, channel, sourcePref, effectiveSource, timeoutMs);
  }

  /**
   * @param {{ force?: boolean, background?: boolean, channel?: UpdateChannel, source?: UpdateSource }} [opts]
   * @returns {Promise<UpdateInfo>}
   */
  async function checkForUpdates({ force = false, background = false, channel: channelOverride, source: sourceOverride } = {}) {
    const current = currentVersion();
    const currentIsPrerelease = isPrereleaseVersion(current);
    const channel = activeChannel(channelOverride);
    const sourcePref = activeSource(sourceOverride);
    if (SHOTS) {
      return {
        current,
        currentIsPrerelease,
        latest: current,
        channel,
        source: sourcePref,
        resolvedSource: null,
        isPrerelease: currentIsPrerelease,
        aheadOfStable: false,
        hasUpdate: false,
        canAutoUpdate: false,
        releaseUrl: sourcePref === "mirror" ? MIRROR_PAGE : RELEASES_PAGE,
        skipped: true,
      };
    }
    if (
      !force
      && updateCache
      && updateCache.channel === channel
      && updateCache.source === sourcePref
      && updateCache.checkedAt
      && Date.now() - updateCache.checkedAt < CACHE_TTL_MS
    ) {
      return updateCache;
    }
    if (inFlightCheck && inFlightChannel === channel && inFlightSource === sourcePref) return inFlightCheck;

    const seq = ++checkSeq;
    inFlightChannel = channel;
    inFlightSource = sourcePref;
    inFlightSeq = seq;
    inFlightCheck = (async () => {
      /** @type {UpdateSource | EffectiveUpdateSource} */
      let errorSource = sourcePref === "mirror" ? "mirror" : "github";
      try {
        /** @type {UpdateInfo} */
        let result;
        if (sourcePref === "github") {
          errorSource = "github";
          result = await checkSingleSource(current, channel, sourcePref, "github", { timeoutMs: DEFAULT_FETCH_TIMEOUT_MS });
        } else if (sourcePref === "mirror") {
          errorSource = "mirror";
          result = await checkSingleSource(current, channel, sourcePref, "mirror", { timeoutMs: DEFAULT_FETCH_TIMEOUT_MS });
        } else {
          // Auto mode: prefer GitHub official, automatically fall back to CF mirror on timeout / network / 403 error.
          const au = getElectronUpdater();
          let tryGitHub = true;
          if (au) {
            tryGitHub = await probeGitHubForAuto(autoGithubTimeoutMs);
          }
          if (!tryGitHub) {
            errorSource = "auto";
            result = await checkSingleSource(current, channel, sourcePref, "mirror", { timeoutMs: DEFAULT_FETCH_TIMEOUT_MS });
          } else {
            try {
              errorSource = "github";
              result = await checkSingleSource(current, channel, sourcePref, "github", { timeoutMs: autoGithubTimeoutMs });
            } catch (ghErr) {
              if (!isFallbackEligibleError(ghErr)) throw ghErr;
              appendUpdaterLog(
                "WARN",
                `GitHub check failed [channel=${channel}] (${ghErr instanceof Error ? ghErr.message : String(ghErr)}); automatically falling back to mirror (${mirrorHost})`,
              );
              errorSource = "auto";
              result = await checkSingleSource(current, channel, sourcePref, "mirror", { timeoutMs: DEFAULT_FETCH_TIMEOUT_MS });
            }
          }
        }
        if (seq === checkSeq) {
          updateCache = result;
          publishUpdateStatus(result);
        }
        return result;
      } catch (e) {
        const rawMsg = e instanceof Error ? (e.stack || e.message) : String(e);
        const userMsg = formatUpdaterError(e, errorSource);
        appendUpdaterLog("ERROR", `checkForUpdates [channel=${channel}, source=${sourcePref}] failed: ${rawMsg}`);
        if (
          background
          && seq === checkSeq
          && updateCache
          && !updateCache.error
          && updateCache.channel === channel
          && updateCache.source === sourcePref
        ) {
          // Keep previously detected update state intact across transient offline/sleep wake failures.
          return updateCache;
        }
        /** @type {UpdateInfo} */
        const result = {
          current,
          currentIsPrerelease,
          latest: null,
          channel,
          source: sourcePref,
          resolvedSource: null,
          isPrerelease: false,
          aheadOfStable: false,
          hasUpdate: false,
          canAutoUpdate: false,
          autoUpdateKind: null,
          releaseUrl: sourcePref === "github" ? RELEASES_PAGE : MIRROR_PAGE,
          downloadUrl: null,
          assetName: null,
          assetSize: null,
          publishedAt: null,
          notes: "",
          checkedAt: Date.now(),
          error: userMsg,
        };
        if (!background && seq === checkSeq) publishUpdateStatus(result);
        return result;
      } finally {
        if (inFlightSeq === seq) {
          inFlightCheck = null;
          inFlightChannel = null;
          inFlightSource = null;
          inFlightSeq = 0;
        }
      }
    })();

    return inFlightCheck;
  }

  /** @returns {Promise<InstallUpdateResult>} */
  async function startInAppUpdate() {
    if (SHOTS || !PACKAGED || FAKE) return { ok: false, error: "开发或模拟模式下不执行覆盖升级，请使用正式安装版体验。" };
    if (deps.runtime?.trial) return { ok: false, error: "新版正在启动，请稍后重试。" };
    if (!WINDOWS && !store) return { ok: false, error: "请点击「下载新版本」安装完整版本。" };
    if (updateJob.active) return { ok: false, error: "更新任务正在进行中。" };
    if (checkFirmwareBusy()) {
      return { ok: false, error: "正在刷写屏幕固件或处于 20 秒重启静默保护期，请等待完成后再更新应用。" };
    }
    const au = getElectronUpdater();
    if (!au && !store) return { ok: false, error: "自动更新组件未就绪，请点击「浏览器下载」手动安装。" };

    const channel = activeChannel();
    const sourcePref = activeSource();
    const freshCache = updateCache
      && updateCache.channel === channel
      && updateCache.source === sourcePref
      && updateCache.hasUpdate
      && updateCache.canAutoUpdate
      && updateCache.checkedAt
      && (Date.now() - updateCache.checkedAt < CACHE_TTL_MS);
    const info = freshCache ? updateCache : await checkForUpdates({ force: true, channel, source: sourcePref });
    if (!info || info.error) return { ok: false, error: (info && info.error) || "检查更新失败" };
    if (!info.hasUpdate) {
      return {
        ok: false,
        error: info.aheadOfStable
          ? "当前正在运行测试版，且高于正式版通道最新版本；将在更高正式版发布后自动升级，如需立即回退请点击「浏览器下载正式版」。"
          : (info.assetMissingForArch
            ? `远端已发布 v${info.latest}，但尚未提供当前架构（${info.arch || normalizeArch(processObj && processObj.arch)}）安装包。`
            : "当前已是最新版本。"),
      };
    }
    if (updateJob.active || checkFirmwareBusy()) return { ok: false, error: "更新或刷写正在进行中。" };
    const plan = plans.get(info);
    if (!plan && (!au || !info.canAutoUpdate || info.autoUpdateKind !== "electron-updater")) {
      return { ok: false, error: "此版本需要下载完整安装包，请点击「下载新版本」。" };
    }

    let activeInfo = info;
    /** @type {EffectiveUpdateSource} */
    let effectiveSource = activeInfo.resolvedSource === "mirror"
      ? "mirror"
      : (sourcePref === "mirror" ? "mirror" : "github");
    let fellBackToMirror = false;
    const versionLabel = activeInfo.isPrerelease ? `测试版 v${activeInfo.latest}` : `v${activeInfo.latest}`;
    emitUpdateProgress({
      active: true,
      state: "downloading",
      version: activeInfo.latest,
      assetName: activeInfo.assetName || null,
      percent: 0,
      transferred: 0,
      total: activeInfo.assetSize || 0,
      bytesPerSecond: 0,
      message: effectiveSource === "mirror"
        ? `正在通过国内镜像源下载 ${versionLabel}…`
        : `正在连接更新源并下载 ${versionLabel}…`,
    });

    const controller = new AbortController();
    const token = !plan && CancellationTokenCtor ? new CancellationTokenCtor() : {
      cancelled: false,
      cancel() { this.cancelled = true; controller.abort(); },
    };
    activeCancellationToken = token;

    /** @type {(() => void) | undefined} */
    let activate;
    /** @param {EffectiveUpdateSource} source */
    async function download(source) {
      if (!plan) return au.downloadUpdate(token);
      if (!store || !net?.fetch || !deps.restart) throw new Error("更新组件未就绪");
      activate = await require("./modules").stageRelease({
        store, plan, version: activeInfo.latest, signal: controller.signal, fetcher: net.fetch.bind(net),
        runtime: deps.runtime, dataDir,
        assetUrl: (tag, name) => buildAssetDownloadUrl(source, tag, name),
        progress: data => emitUpdateProgress({ ...data, active: true, state: "downloading" }),
      });
    }
    let stoppedService = false;
    installRecovered = false;
    try {
      try {
        await download(effectiveSource);
      } catch (dlErr) {
        const errObj = /** @type {any} */ (dlErr);
        const wasCancelled = !!(token.cancelled || (errObj && (errObj.cancelled || errObj.canceled || errObj.name === "CancellationError")));
        if (sourcePref === "auto" && effectiveSource === "github" && !wasCancelled && isFallbackEligibleError(dlErr)) {
          appendUpdaterLog(
            "WARN",
            `GitHub downloadUpdate failed (${dlErr instanceof Error ? dlErr.message : String(dlErr)}); falling back to mirror (${mirrorHost})`,
          );
          fellBackToMirror = true;
          emitUpdateProgress({
            active: true,
            state: "downloading",
            version: activeInfo.latest,
            assetName: activeInfo.assetName || null,
            percent: 0,
            transferred: 0,
            total: activeInfo.assetSize || 0,
            bytesPerSecond: 0,
            message: `连接 GitHub 下载受阻，正在切换国内镜像源重试 ${versionLabel}…`,
          });
          if (plan) {
            effectiveSource = "mirror";
            await download(effectiveSource);
          } else {
            const mirrorInfo = await checkViaElectronUpdater(currentVersion(), au, channel, sourcePref, "mirror");
            if (token.cancelled) {
              throw Object.assign(new Error("Cancelled"), { name: "CancellationError" });
            }
            if (!mirrorInfo.hasUpdate || !mirrorInfo.canAutoUpdate) {
              throw new Error("国内镜像源暂未获取到可更新版本，请稍后重试或改用浏览器下载");
            }
            activeInfo = mirrorInfo;
            effectiveSource = "mirror";
            updateCache = mirrorInfo;
            publishUpdateStatus(mirrorInfo);
            const mirrorLabel = mirrorInfo.isPrerelease ? `测试版 v${mirrorInfo.latest}` : `v${mirrorInfo.latest}`;
            emitUpdateProgress({
              active: true,
              state: "downloading",
              version: mirrorInfo.latest,
              assetName: mirrorInfo.assetName || null,
              percent: 0,
              transferred: 0,
              total: mirrorInfo.assetSize || 0,
              bytesPerSecond: 0,
              message: `正在通过国内镜像源下载 ${mirrorLabel}…`,
            });
            await au.downloadUpdate(token);
          }
        } else {
          throw dlErr;
        }
      }
      if (token.cancelled) throw new Error("Cancelled");
      activeCancellationToken = null;
      if (checkFirmwareBusy()) {
        throw new Error("检测到屏幕固件刷写正在进行，已推迟安装更新。");
      }
      emitUpdateProgress({
        active: true,
        state: "installing",
        percent: 100,
        bytesPerSecond: 0,
        message: `校验通过，正在退出并静默升级至 v${activeInfo.latest}（完成后自动重启）…`,
      });
      clearPreviewCache();
      if (setInstallingUpdate) setInstallingUpdate(true);
      setQuitting(true);
      stoppedService = true;
      await stopService({ force: true });
      if (plan) {
        if (!activate || !deps.restart || checkFirmwareBusy()) throw new Error("暂时无法切换版本");
        activate();
        deps.restart();
        return { ok: true, installing: true, version: activeInfo.latest || undefined };
      }
      installHandoffActive = true;
      au.quitAndInstall(true, true);
      if (!installHandoffActive) {
        return { ok: false, error: updateJob.message || "启动安装程序失败，请改用浏览器下载安装。" };
      }
      return { ok: true, installing: true, version: activeInfo.latest || undefined };
    } catch (e) {
      installHandoffActive = false;
      activeCancellationToken = null;
      if (setInstallingUpdate) setInstallingUpdate(false);
      setQuitting(false);
      const err = /** @type {any} */ (e);
      const cancelled = !!(token.cancelled || (err && (err.cancelled || err.canceled || err.name === "CancellationError")));
      const msg = cancelled ? "已取消更新下载" : formatUpdaterError(err, fellBackToMirror ? "auto" : effectiveSource);
      appendUpdaterLog(cancelled ? "INFO" : "ERROR", `startInAppUpdate ${cancelled ? "cancelled" : "failed"}: ${err instanceof Error ? (err.stack || err.message) : String(err)}`);
      emitUpdateProgress({
        active: false,
        state: cancelled ? "cancelled" : "error",
        bytesPerSecond: 0,
        message: msg,
      });
      if (stoppedService && !installRecovered && onInstallFailed) {
        installRecovered = true;
        try { onInstallFailed(err); } catch { /* ignore */ }
      }
      return { ok: false, cancelled, error: msg };
    }
  }

  /** @returns {ActionResult} */
  function cancelInAppUpdate() {
    if (!updateJob.active || updateJob.state === "installing") {
      return { ok: false, error: updateJob.state === "installing" ? "正在执行静默安装切换，无法取消。" : "当前没有进行中的下载。" };
    }
    if (activeCancellationToken) {
      activeCancellationToken.cancel();
      return { ok: true };
    }
    return { ok: false, error: "无法取消当前下载。" };
  }

  function abortActiveUpdate() {
    if (activeCancellationToken) {
      try { activeCancellationToken.cancel(); } catch { /* ignore */ }
    }
  }

  return {
    RELEASES_PAGE,
    MIRROR_HOST: mirrorHost,
    MIRROR_PAGE,
    canonicalReleaseUrl: canonicalUrlForUpdater,
    getUpdateCache: () => updateCache,
    invalidateUpdateCache,
    snapshotUpdateJob,
    fetchJsonHttps,
    checkForUpdates,
    startInAppUpdate,
    cancelInAppUpdate,
    abortActiveUpdate,
    cleanupPendingUpdateCache,
  };
}

module.exports = {
  createUpdater,
  REPO_SLUG,
  DEFAULT_MIRROR_HOST,
  RELEASES_PAGE,
  parseSemver,
  compareSemver,
  isPrereleaseVersion,
  resolveUpdateChannel,
  resolveUpdateSource,
  normalizeMirrorHost,
  resolveMirrorHost,
  normalizeArch,
  detectInstallerArch,
  extractVersionFromInstallerName,
  selectAssetForPlatformArch,
  selectManifestExeForArch,
  releaseHasPlatformAssets,
  selectLatestReleaseFromList,
  resolveManifestChannelForRelease,
  isAllowedGitHubUrl,
  isAllowedReleaseUrl,
  canonicalReleaseUrl,
  isFallbackEligibleError,
  normalizeReleaseNotes,
  formatUpdaterError,
};
