// Cloudflare Worker official website & release mirror for AULA Neos75 Screen.
// Strictly scoped to a single public GitHub repository:
//   - GET /                         : Official product website & live mirror download center
//   - GET /favicon.svg              : Inline SVG chrome-ring favicon
//   - GET /og-image.jpg             : Open Graph / Twitter Card social preview image
//   - GET /robots.txt               : Search crawler directives & sitemap pointer
//   - GET /sitemap.xml              : XML sitemap with dynamic release lastmod
//   - GET /llms.txt                 : Concise Markdown overview for AI search engines (GEO)
//   - GET /health                   : Lightweight health check
//   - GET /api/v3/repos/<repo>/...  : Edge-cached GitHub Releases API proxy (macOS & electron-updater)
//   - GET /<repo>/releases.atom     : Edge-cached GitHub Releases Atom feed (electron-updater)
//   - GET/HEAD /<repo>/releases/download/<tag>/<file> : Streamed asset proxy with Range support (.blockmap)

import { PLACEHOLDER_ART } from "./demo-art.mjs";
import { DEMO_BINARY_ASSETS, DEMO_TEXT_ASSETS } from "./demo-bundle.mjs";
import { OG_IMAGE_BASE64, OG_IMAGE_CONTENT_TYPE } from "./og-image.mjs";
import {
  FAVICON_SVG,
  compareSemver,
  escapeHtml,
  parseSemver,
  renderLlmsTxt,
  renderOfficialSite,
  renderRobotsTxt,
  renderSitemapXml,
} from "./site.mjs";

export {
  FAVICON_SVG,
  compareSemver,
  escapeHtml,
  parseSemver,
  renderLlmsTxt,
  renderOfficialSite,
  renderOfficialSite as renderDownloadPage,
  renderRobotsTxt,
  renderSitemapXml,
};

const DEFAULT_REPO_SLUG = "Tsukumi233/aula-neos75-screen";
const USER_AGENT = "Neos75Screen-CF-Mirror/1.0";
const API_CACHE_TTL_SECONDS = 120;
const YML_CACHE_TTL_SECONDS = 60;
const PAGE_CACHE_TTL_SECONDS = 120;
const MAX_REDIRECTS = 4;

const SAFE_TAG_RE = /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$/;
const SAFE_ASSET_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/;
const ALLOWED_ASSET_EXT_RE = /\.(?:exe|blockmap|yml|dmg|zip|sha256|txt|n75)$/i;

/** @param {string} b64 */
function decodeBase64(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

/** @param {string} pathname @param {string} method */
function serveDemoAsset(pathname, method) {
  if (Object.prototype.hasOwnProperty.call(DEMO_TEXT_ASSETS, pathname)) {
    const asset = DEMO_TEXT_ASSETS[pathname];
    return new Response(method === "HEAD" ? null : asset.body, {
      status: 200,
      headers: {
        "Content-Type": asset.contentType,
        "Cache-Control": "public, max-age=3600",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (Object.prototype.hasOwnProperty.call(DEMO_BINARY_ASSETS, pathname)) {
    const asset = DEMO_BINARY_ASSETS[pathname];
    return new Response(method === "HEAD" ? null : decodeBase64(asset.base64), {
      status: 200,
      headers: {
        "Content-Type": asset.contentType,
        "Cache-Control": "public, max-age=86400",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (pathname.startsWith("/demo/art/")) {
    const name = pathname.slice("/demo/art/".length);
    if (Object.prototype.hasOwnProperty.call(PLACEHOLDER_ART, name)) {
      return new Response(method === "HEAD" ? null : PLACEHOLDER_ART[name], {
        status: 200,
        headers: {
          "Content-Type": "image/svg+xml; charset=utf-8",
          "Cache-Control": "public, max-age=86400",
          "X-Robots-Tag": "noindex, nofollow",
          "X-Neos75-Mirror": "cf-worker",
        },
      });
    }
  }
  return null;
}

/** @param {string} rawUrl */
export function isAllowedUpstreamAssetHost(rawUrl) {
  try {
    const u = new URL(rawUrl);
    if (u.protocol !== "https:") return false;
    if (u.username || u.password || u.port) return false;
    const host = u.hostname.toLowerCase();
    return host === "github.com" || host.endsWith(".githubusercontent.com");
  } catch {
    return false;
  }
}

/** @param {Record<string, any>} env @param {string} [accept] */
function buildGitHubApiHeaders(env, accept = "application/vnd.github+json") {
  /** @type {Record<string, string>} */
  const headers = {
    "User-Agent": USER_AGENT,
    Accept: accept,
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (env && typeof env.GITHUB_TOKEN === "string" && env.GITHUB_TOKEN.trim()) {
    headers.Authorization = `Bearer ${env.GITHUB_TOKEN.trim()}`;
  }
  return headers;
}

/**
 * Fetch an upstream URL with optional Cloudflare Cache API caching (200 OK only).
 * @param {object} opts
 * @param {string} opts.upstreamUrl
 * @param {string} opts.cacheKeyUrl
 * @param {Record<string, string>} opts.headers
 * @param {number} opts.ttlSeconds
 * @param {string} opts.contentTypeFallback
 * @param {typeof fetch} opts.fetchFn
 * @param {any} opts.cache
 * @param {any} opts.ctx
 */
async function fetchCachedUpstream({
  upstreamUrl,
  cacheKeyUrl,
  headers,
  ttlSeconds,
  contentTypeFallback,
  fetchFn,
  cache,
  ctx,
}) {
  const cacheReq = new Request(cacheKeyUrl, { method: "GET" });
  if (cache) {
    try {
      const hit = await cache.match(cacheReq);
      if (hit) {
        /** @type {Record<string, string>} */
        const hitHeaders = {};
        hit.headers.forEach((v, k) => { hitHeaders[k.toLowerCase()] = v; });
        hitHeaders["x-neos75-mirror"] = "cf-worker";
        hitHeaders["x-neos75-cache"] = "HIT";
        return new Response(hit.body, { status: hit.status, headers: hitHeaders });
      }
    } catch {
      // Ignore cache read error and proceed to upstream.
    }
  }

  const upstream = await fetchFn(upstreamUrl, {
    method: "GET",
    headers,
    redirect: "follow",
  });

  /** @type {Record<string, string>} */
  const outHeaders = {
    "Content-Type": upstream.headers.get("content-type") || contentTypeFallback,
    "X-Robots-Tag": "noindex, nofollow",
    "X-Neos75-Mirror": "cf-worker",
    "X-Neos75-Cache": "MISS",
  };
  const etag = upstream.headers.get("etag");
  if (etag) outHeaders.ETag = etag;

  if (upstream.status === 200) {
    outHeaders["Cache-Control"] = `public, max-age=${ttlSeconds}, s-maxage=${ttlSeconds}`;
    const body = await upstream.arrayBuffer();
    const response = new Response(body, { status: 200, headers: outHeaders });
    if (cache) {
      const putPromise = cache.put(cacheReq, response.clone()).catch(() => {});
      if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(putPromise);
      else await putPromise;
    }
    return response;
  }

  outHeaders["Cache-Control"] = "no-store";
  return new Response(upstream.body, { status: upstream.status, headers: outHeaders });
}

/**
 * Stream a GitHub Release asset by following redirects inside the Worker so clients never hit blocked domains.
 * Preserves HTTP method (GET/HEAD) and Range headers for electron-updater .blockmap differential downloads.
 * @param {Request} request
 * @param {string} repoSlug
 * @param {string} tag
 * @param {string} filename
 * @param {{ fetchFn: typeof fetch, cache: any, ctx: any }} runtime
 */
async function proxyReleaseAsset(request, repoSlug, tag, filename, { fetchFn, cache, ctx }) {
  const method = request.method === "HEAD" ? "HEAD" : "GET";
  const range = request.headers.get("range");
  const isYml = filename.toLowerCase().endsWith(".yml");
  const cacheableYml = isYml && method === "GET" && !range;
  const normalizedUrl = new URL(request.url);
  const cacheKeyUrl = `${normalizedUrl.origin}/${repoSlug}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(filename)}`;

  if (cacheableYml && cache) {
    try {
      const hit = await cache.match(new Request(cacheKeyUrl, { method: "GET" }));
      if (hit) {
        /** @type {Record<string, string>} */
        const hitHeaders = {};
        hit.headers.forEach((v, k) => { hitHeaders[k.toLowerCase()] = v; });
        hitHeaders["x-neos75-mirror"] = "cf-worker";
        hitHeaders["x-neos75-cache"] = "HIT";
        return new Response(hit.body, { status: hit.status, headers: hitHeaders });
      }
    } catch {
      // Ignore cache miss/error.
    }
  }

  /** @type {Record<string, string>} */
  const forwardHeaders = {
    "User-Agent": USER_AGENT,
    Accept: "*/*",
  };
  for (const h of ["range", "if-range", "if-none-match", "if-modified-since"]) {
    const val = request.headers.get(h);
    if (val) forwardHeaders[h] = val;
  }

  let currentUrl = `https://github.com/${repoSlug}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(filename)}`;
  /** @type {Response | null} */
  let upstream = null;

  for (let hop = 0; hop <= MAX_REDIRECTS; hop++) {
    if (!isAllowedUpstreamAssetHost(currentUrl)) {
      return new Response("Blocked upstream redirect host", { status: 502 });
    }
    const res = await fetchFn(currentUrl, {
      method,
      headers: forwardHeaders,
      redirect: "manual",
    });
    const loc = res.headers.get("location");
    if (res.status >= 300 && res.status < 400 && loc) {
      if (res.body && typeof res.body.cancel === "function") {
        try { await res.body.cancel(); } catch { /* ignore */ }
      }
      if (hop === MAX_REDIRECTS) {
        return new Response("Too many upstream redirects", { status: 502 });
      }
      try {
        currentUrl = new URL(loc, currentUrl).href;
      } catch {
        return new Response("Invalid upstream redirect", { status: 502 });
      }
      continue;
    }
    upstream = res;
    break;
  }

  if (!upstream) {
    return new Response("Upstream asset unavailable", { status: 502 });
  }

  /** @type {Record<string, string>} */
  const outHeaders = {};
  for (const h of [
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
    "content-disposition",
  ]) {
    const val = upstream.headers.get(h);
    if (val) outHeaders[h] = val;
  }
  if (!outHeaders["content-disposition"] && !isYml) {
    outHeaders["content-disposition"] = `attachment; filename="${filename}"`;
  }
  outHeaders["X-Robots-Tag"] = "noindex, nofollow";
  outHeaders["X-Neos75-Mirror"] = "cf-worker";

  if (cacheableYml && upstream.status === 200) {
    outHeaders["Cache-Control"] = `public, max-age=${YML_CACHE_TTL_SECONDS}, s-maxage=${YML_CACHE_TTL_SECONDS}`;
    outHeaders["X-Neos75-Cache"] = "MISS";
    const buf = await upstream.arrayBuffer();
    const response = new Response(buf, { status: 200, headers: outHeaders });
    if (cache) {
      const putPromise = cache.put(new Request(cacheKeyUrl, { method: "GET" }), response.clone()).catch(() => {});
      if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(putPromise);
      else await putPromise;
    }
    return response;
  }

  if (upstream.status === 200 || upstream.status === 206) {
    outHeaders["Cache-Control"] = isYml ? `public, max-age=${YML_CACHE_TTL_SECONDS}` : "public, max-age=3600";
  } else {
    outHeaders["Cache-Control"] = "no-store";
  }

  return new Response(method === "HEAD" ? null : upstream.body, {
    status: upstream.status,
    headers: outHeaders,
  });
}

/**
 * Main Worker request handler (also exported for unit testing in Node).
 * @param {Request} request
 * @param {Record<string, any>} [env]
 * @param {any} [ctx]
 * @param {{ fetchFn?: typeof fetch, cache?: any }} [deps]
 */
export async function handleRequest(request, env = {}, ctx = null, deps = {}) {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("Method Not Allowed", {
      status: 405,
      headers: { Allow: "GET, HEAD" },
    });
  }

  const repoSlug = (env && typeof env.GITHUB_REPO === "string" && env.GITHUB_REPO.trim())
    ? env.GITHUB_REPO.trim()
    : DEFAULT_REPO_SLUG;
  const fetchFn = deps.fetchFn || fetch;
  let cache = deps.cache;
  if (cache === undefined) {
    if (typeof caches !== "undefined") {
      if (caches.default) cache = caches.default;
      else if (typeof caches.open === "function") {
        try { cache = await caches.open("neos75-mirror"); } catch { cache = null; }
      } else {
        cache = null;
      }
    } else {
      cache = null;
    }
  }
  const url = new URL(request.url);
  const pathname = url.pathname;

  // 1) Health check, static icons/OG image, and SEO/GEO endpoints
  if (pathname === "/health") {
    return new Response(JSON.stringify({ ok: true, repo: repoSlug, worker: "neos75-cf-mirror" }), {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (pathname === "/favicon.svg") {
    return new Response(request.method === "HEAD" ? null : FAVICON_SVG, {
      status: 200,
      headers: {
        "Content-Type": "image/svg+xml; charset=utf-8",
        "Cache-Control": "public, max-age=86400",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (pathname === "/og-image.jpg") {
    return new Response(request.method === "HEAD" ? null : decodeBase64(OG_IMAGE_BASE64), {
      status: 200,
      headers: {
        "Content-Type": OG_IMAGE_CONTENT_TYPE,
        "Cache-Control": "public, max-age=86400",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (pathname === "/robots.txt") {
    return new Response(request.method === "HEAD" ? null : renderRobotsTxt({ siteOrigin: url.origin, repoSlug }), {
      status: 200,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "public, max-age=3600",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (pathname === "/sitemap.xml" || pathname === "/llms.txt") {
    let latestVersion = null;
    let publishedAt = null;
    try {
      const apiRes = await fetchCachedUpstream({
        upstreamUrl: `https://api.github.com/repos/${repoSlug}/releases?per_page=20`,
        cacheKeyUrl: `${url.origin}/api/v3/repos/${repoSlug}/releases?per_page=20`,
        headers: buildGitHubApiHeaders(env),
        ttlSeconds: API_CACHE_TTL_SECONDS,
        contentTypeFallback: "application/json; charset=utf-8",
        fetchFn,
        cache,
        ctx,
      });
      if (apiRes.status === 200) {
        const list = await apiRes.json();
        if (Array.isArray(list)) {
          const valid = list.filter(
            r => r && typeof r === "object" && !r.draft && typeof r.tag_name === "string" && parseSemver(r.tag_name),
          );
          valid.sort((a, b) => (compareSemver(b.tag_name, a.tag_name) || 0));
          const stable = valid.find(r => !r.prerelease && !(parseSemver(r.tag_name)?.pre.length)) || valid[0] || null;
          if (stable) {
            latestVersion = String(stable.tag_name).replace(/^v/i, "");
            publishedAt = typeof stable.published_at === "string" ? stable.published_at : null;
          }
        }
      }
    } catch {
      // Serve valid sitemap/llms.txt even when upstream is temporarily unreachable.
    }
    if (pathname === "/sitemap.xml") {
      const xml = renderSitemapXml({ siteOrigin: url.origin, lastmod: publishedAt });
      return new Response(request.method === "HEAD" ? null : xml, {
        status: 200,
        headers: {
          "Content-Type": "application/xml; charset=utf-8",
          "Cache-Control": "public, max-age=3600",
          "X-Neos75-Mirror": "cf-worker",
        },
      });
    }
    const publishedDate = publishedAt ? (publishedAt.match(/^(\d{4}-\d{2}-\d{2})/)?.[1] || null) : null;
    const md = renderLlmsTxt({ siteOrigin: url.origin, repoSlug, latestVersion, publishedDate });
    return new Response(request.method === "HEAD" ? null : md, {
      status: 200,
      headers: {
        "Content-Type": "text/markdown; charset=utf-8",
        "Cache-Control": "public, max-age=3600",
        "X-Neos75-Mirror": "cf-worker",
      },
    });
  }
  if (pathname.startsWith("/demo/")) {
    const demoRes = serveDemoAsset(pathname, request.method);
    if (demoRes) return demoRes;
    return new Response("Not Found", {
      status: 404,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  }

  // 2) Official product website & live mirror download center
  if (pathname === "/" || pathname === "/index.html" || pathname === "/download") {
    const rawTag = url.searchParams.get("tag");
    const requestedTag = rawTag && SAFE_TAG_RE.test(rawTag.trim()) ? rawTag.trim() : null;
    const panUrl = env && typeof env.BAIDU_PAN_URL === "string" ? env.BAIDU_PAN_URL.trim() : "";
    const panCode = env && typeof env.BAIDU_PAN_CODE === "string" ? env.BAIDU_PAN_CODE.trim() : "";
    try {
      const apiRes = await fetchCachedUpstream({
        upstreamUrl: `https://api.github.com/repos/${repoSlug}/releases?per_page=20`,
        cacheKeyUrl: `${url.origin}/api/v3/repos/${repoSlug}/releases?per_page=20`,
        headers: buildGitHubApiHeaders(env),
        ttlSeconds: API_CACHE_TTL_SECONDS,
        contentTypeFallback: "application/json; charset=utf-8",
        fetchFn,
        cache,
        ctx,
      });
      if (apiRes.status !== 200) {
        const html = renderOfficialSite({
          repoSlug,
          origin: url.origin,
          releases: null,
          requestedTag,
          panUrl,
          panCode,
          error: `上游 GitHub 返回 HTTP ${apiRes.status}，请稍后再试。`,
        });
        return new Response(request.method === "HEAD" ? null : html, {
          status: 502,
          headers: {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Neos75-Mirror": "cf-worker",
          },
        });
      }
      const releases = await apiRes.json();
      const html = renderOfficialSite({ repoSlug, origin: url.origin, releases, requestedTag, panUrl, panCode });
      return new Response(request.method === "HEAD" ? null : html, {
        status: 200,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": `public, max-age=${PAGE_CACHE_TTL_SECONDS}, s-maxage=${PAGE_CACHE_TTL_SECONDS}`,
          "X-Neos75-Mirror": "cf-worker",
        },
      });
    } catch {
      const html = renderOfficialSite({
        repoSlug,
        origin: url.origin,
        releases: null,
        requestedTag,
        panUrl,
        panCode,
        error: "拉取 GitHub Releases 信息失败，请稍后刷新重试。",
      });
      return new Response(request.method === "HEAD" ? null : html, {
        status: 502,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-store",
          "X-Robots-Tag": "noindex, nofollow",
          "X-Neos75-Mirror": "cf-worker",
        },
      });
    }
  }

  // 3) GitHub Releases API proxy (used by electron-updater custom host & macOS API checks)
  const apiLatestPath = `/api/v3/repos/${repoSlug}/releases/latest`;
  const apiListPath = `/api/v3/repos/${repoSlug}/releases`;
  if (pathname === apiLatestPath) {
    const res = await fetchCachedUpstream({
      upstreamUrl: `https://api.github.com/repos/${repoSlug}/releases/latest`,
      cacheKeyUrl: `${url.origin}${apiLatestPath}`,
      headers: buildGitHubApiHeaders(env),
      ttlSeconds: API_CACHE_TTL_SECONDS,
      contentTypeFallback: "application/json; charset=utf-8",
      fetchFn,
      cache,
      ctx,
    });
    return request.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
  }
  if (pathname === apiListPath) {
    const perPageNum = Number.parseInt(url.searchParams.get("per_page") || "20", 10);
    const perPage = Number.isFinite(perPageNum) ? Math.max(1, Math.min(30, perPageNum)) : 20;
    const pageNum = Number.parseInt(url.searchParams.get("page") || "1", 10);
    const page = Number.isFinite(pageNum) ? Math.max(1, Math.min(5, pageNum)) : 1;
    const query = page > 1 ? `per_page=${perPage}&page=${page}` : `per_page=${perPage}`;
    const res = await fetchCachedUpstream({
      upstreamUrl: `https://api.github.com/repos/${repoSlug}/releases?${query}`,
      cacheKeyUrl: `${url.origin}${apiListPath}?${query}`,
      headers: buildGitHubApiHeaders(env),
      ttlSeconds: API_CACHE_TTL_SECONDS,
      contentTypeFallback: "application/json; charset=utf-8",
      fetchFn,
      cache,
      ctx,
    });
    return request.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
  }

  // 4) GitHub Releases Atom feed (used by electron-updater GitHubProvider)
  if (pathname === `/${repoSlug}/releases.atom`) {
    const res = await fetchCachedUpstream({
      upstreamUrl: `https://github.com/${repoSlug}/releases.atom`,
      cacheKeyUrl: `${url.origin}/${repoSlug}/releases.atom`,
      headers: {
        "User-Agent": USER_AGENT,
        Accept: "application/atom+xml, application/xml, text/xml, */*",
      },
      ttlSeconds: API_CACHE_TTL_SECONDS,
      contentTypeFallback: "application/atom+xml; charset=utf-8",
      fetchFn,
      cache,
      ctx,
    });
    return request.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
  }

  // 5) Friendly redirect for browser release page paths
  if (pathname === `/${repoSlug}/releases` || pathname === `/${repoSlug}/releases/`) {
    return new Response(null, { status: 302, headers: { Location: `${url.origin}/#download` } });
  }
  if (pathname === `/${repoSlug}/releases/latest`) {
    const accept = (request.headers.get("accept") || "").toLowerCase();
    if (accept.includes("application/json")) {
      const res = await fetchCachedUpstream({
        upstreamUrl: `https://api.github.com/repos/${repoSlug}/releases/latest`,
        cacheKeyUrl: `${url.origin}${apiLatestPath}`,
        headers: buildGitHubApiHeaders(env),
        ttlSeconds: API_CACHE_TTL_SECONDS,
        contentTypeFallback: "application/json; charset=utf-8",
        fetchFn,
        cache,
        ctx,
      });
      return request.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
    }
    return new Response(null, { status: 302, headers: { Location: `${url.origin}/#download` } });
  }
  const tagPrefix = `/${repoSlug}/releases/tag/`;
  if (pathname.startsWith(tagPrefix)) {
    let rawTag;
    try {
      rawTag = decodeURIComponent(pathname.slice(tagPrefix.length));
    } catch {
      return new Response("Bad Request", { status: 400 });
    }
    if (SAFE_TAG_RE.test(rawTag)) {
      return new Response(null, {
        status: 302,
        headers: { Location: `${url.origin}/?tag=${encodeURIComponent(rawTag)}#download` },
      });
    }
    return new Response("Not Found", { status: 404 });
  }

  // 6) Release asset download proxy (installers, .blockmap, latest.yml, beta.yml, macOS dmg/zip)
  const dlPrefix = `/${repoSlug}/releases/download/`;
  if (pathname.startsWith(dlPrefix)) {
    const rest = pathname.slice(dlPrefix.length);
    const slash = rest.indexOf("/");
    if (slash <= 0 || rest.indexOf("/", slash + 1) !== -1) {
      return new Response("Not Found", { status: 404 });
    }
    let tag;
    let filename;
    try {
      tag = decodeURIComponent(rest.slice(0, slash));
      filename = decodeURIComponent(rest.slice(slash + 1));
    } catch {
      return new Response("Bad Request", { status: 400 });
    }
    if (!SAFE_TAG_RE.test(tag) || !SAFE_ASSET_NAME_RE.test(filename) || filename.includes("..") || !ALLOWED_ASSET_EXT_RE.test(filename)) {
      return new Response("Not Found", { status: 404 });
    }
    return proxyReleaseAsset(request, repoSlug, tag, filename, { fetchFn, cache, ctx });
  }

  return new Response("Not Found", {
    status: 404,
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
}

export default {
  /**
   * @param {Request} request
   * @param {Record<string, any>} env
   * @param {any} ctx
   */
  fetch(request, env, ctx) {
    return handleRequest(request, env, ctx);
  },
};
