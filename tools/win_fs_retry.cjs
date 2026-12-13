"use strict";

// Node --require preload for Windows electron-builder runs.
//
// electron-builder 26 writes the newly unpacked executable back-to-back
// (asar integrity in electronWin.js, then icon/version resources in resEdit.js)
// using bare fs/promises.writeFile with no retry. On Windows, Defender / AV
// real-time scanning often holds a brief handle right after the first write,
// triggering transient EBUSY/EPERM/EACCES errors. Retrying only transient lock
// codes on Windows avoids failing the build without touching node_modules.

const fs = require("node:fs");
const fsPromises = require("node:fs/promises");
const path = require("node:path");

const INSTALL_KEY = Symbol.for("neos75.winFsRetryInstalled");
const RETRYABLE_CODES = new Set(["EBUSY", "EPERM", "EACCES", "EMFILE", "ENFILE"]);
const DEFAULT_MAX_RETRIES = 15;
const DEFAULT_BASE_DELAY_MS = 60;
const DEFAULT_MAX_DELAY_MS = 600;

const PROMISE_METHODS = ["writeFile", "open", "rename", "unlink", "rm", "copyFile", "truncate", "chmod"];
const CALLBACK_METHODS = ["writeFile", "open", "rename", "unlink", "rm", "copyFile", "truncate"];
const SYNC_METHODS = ["writeFileSync", "openSync", "renameSync", "unlinkSync", "rmSync", "copyFileSync"];

const SLEEP_VIEW = new Int32Array(new SharedArrayBuffer(4));

function isRetryable(err) {
  return Boolean(err && typeof err === "object" && RETRYABLE_CODES.has(err.code));
}

function delayMs(attempt, baseDelayMs = DEFAULT_BASE_DELAY_MS, maxDelayMs = DEFAULT_MAX_DELAY_MS) {
  return Math.min(maxDelayMs, Math.round(baseDelayMs * Math.pow(1.45, attempt)));
}

function targetLabel(args) {
  const first = args && args[0];
  if (typeof first === "string" && first) return path.win32.basename(first);
  if (first instanceof URL) return path.win32.basename(first.pathname || String(first));
  if (Buffer.isBuffer(first)) return path.win32.basename(first.toString("utf8"));
  return "file";
}

function logRetry(op, args, code) {
  try {
    process.stderr.write(`[win-fs-retry] ${op} ${targetLabel(args)} hit ${code}, retrying...\n`);
  } catch {
    // Never let logging disrupt file operations.
  }
}

function sleepAsync(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function sleepSync(ms) {
  if (ms <= 0) return;
  Atomics.wait(SLEEP_VIEW, 0, 0, ms);
}

async function retryAsync(op, fn, args, opts = {}) {
  const maxRetries = opts.maxRetries ?? DEFAULT_MAX_RETRIES;
  const baseDelayMs = opts.baseDelayMs ?? DEFAULT_BASE_DELAY_MS;
  const maxDelayMs = opts.maxDelayMs ?? DEFAULT_MAX_DELAY_MS;
  const sleep = opts.sleep ?? sleepAsync;
  const onRetry = opts.onRetry ?? logRetry;
  let logged = false;
  for (let attempt = 0; ; attempt++) {
    try {
      return await fn(...args);
    } catch (err) {
      if (!isRetryable(err) || attempt >= maxRetries) throw err;
      if (!logged) {
        onRetry(op, args, err.code);
        logged = true;
      }
      await sleep(delayMs(attempt, baseDelayMs, maxDelayMs));
    }
  }
}

function retrySync(op, fn, args, opts = {}) {
  const maxRetries = opts.maxRetries ?? DEFAULT_MAX_RETRIES;
  const baseDelayMs = opts.baseDelayMs ?? DEFAULT_BASE_DELAY_MS;
  const maxDelayMs = opts.maxDelayMs ?? DEFAULT_MAX_DELAY_MS;
  const sleep = opts.sleepSync ?? sleepSync;
  const onRetry = opts.onRetry ?? logRetry;
  let logged = false;
  for (let attempt = 0; ; attempt++) {
    try {
      return fn(...args);
    } catch (err) {
      if (!isRetryable(err) || attempt >= maxRetries) throw err;
      if (!logged) {
        onRetry(op, args, err.code);
        logged = true;
      }
      sleep(delayMs(attempt, baseDelayMs, maxDelayMs));
    }
  }
}

function wrapCallback(op, orig, opts = {}) {
  const maxRetries = opts.maxRetries ?? DEFAULT_MAX_RETRIES;
  const baseDelayMs = opts.baseDelayMs ?? DEFAULT_BASE_DELAY_MS;
  const maxDelayMs = opts.maxDelayMs ?? DEFAULT_MAX_DELAY_MS;
  const schedule = opts.schedule ?? ((fn, ms) => setTimeout(fn, ms));
  const onRetry = opts.onRetry ?? logRetry;
  return function wrappedCallback(...args) {
    const cb = args.length > 0 ? args[args.length - 1] : null;
    if (typeof cb !== "function") return orig.apply(this, args);
    const callArgs = args.slice(0, -1);
    let logged = false;
    const attemptCall = attempt => {
      orig.call(this, ...callArgs, (err, ...rest) => {
        if (isRetryable(err) && attempt < maxRetries) {
          if (!logged) {
            onRetry(op, callArgs, err.code);
            logged = true;
          }
          schedule(() => attemptCall(attempt + 1), delayMs(attempt, baseDelayMs, maxDelayMs));
          return;
        }
        cb(err, ...rest);
      });
    };
    return attemptCall(0);
  };
}

function install(opts = {}) {
  const force = Boolean(opts.force);
  const targets = opts.targets || { fs, fsPromises };
  if (!force && process.platform !== "win32") return false;
  if (!opts.targets && globalThis[INSTALL_KEY]) return false;

  const pTargets = new Set();
  if (targets.fsPromises) pTargets.add(targets.fsPromises);
  if (targets.fs && targets.fs.promises) pTargets.add(targets.fs.promises);

  for (const prom of pTargets) {
    for (const method of PROMISE_METHODS) {
      if (typeof prom[method] !== "function") continue;
      const orig = prom[method].bind(prom);
      prom[method] = (...args) => retryAsync(method, orig, args, opts);
    }
  }

  if (targets.fs) {
    for (const method of CALLBACK_METHODS) {
      if (typeof targets.fs[method] !== "function") continue;
      targets.fs[method] = wrapCallback(method, targets.fs[method], opts);
    }
    for (const method of SYNC_METHODS) {
      if (typeof targets.fs[method] !== "function") continue;
      const orig = targets.fs[method].bind(targets.fs);
      targets.fs[method] = (...args) => retrySync(method, orig, args, opts);
    }
  }

  if (!opts.targets) globalThis[INSTALL_KEY] = true;
  return true;
}

if (process.platform === "win32") {
  install();
}

module.exports = {
  RETRYABLE_CODES,
  isRetryable,
  delayMs,
  retryAsync,
  retrySync,
  wrapCallback,
  install,
};
