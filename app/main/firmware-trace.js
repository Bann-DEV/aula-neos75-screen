"use strict";

// Record milestones, not console output. Only explicitly allowed fields survive export.
const FILE = "firmware-history.jsonl";
const LIMIT = 256;

/** @returns {Record<string, any>} */
function fields(value) {
  const result = {};
  if (!value || typeof value !== "object") return result;
  for (const k of ["at_ms", "job", "step", "total", "targetVersion", "version", "patch_version", "flags", "flags2",
    "confirmed", "dual_confirmed", "cache_confirmed", "first_ms", "observed_s", "seq", "bytes", "wait_s",
    "winerror", "sectors", "percent", "elapsed_ms", "overflow_count", "flips", "ring_peak", "tx_peak"]) {
    if (Number.isFinite(value[k])) result[k] = value[k];
  }
  for (const k of ["force", "rescue", "dual_active", "dual_serialized", "cache", "display_verified", "baseline_verified", "trial_pending", "dfu_present", "realtime"]) {
    if (typeof value[k] === "boolean") result[k] = value[k];
  }
  for (const k of ["event", "mode", "phase", "channel", "kind", "code", "state", "error_code", "target", "restoreSource"]) {
    if (typeof value[k] === "string" && /^[a-zA-Z0-9_-]{1,48}$/.test(value[k])) result[k] = value[k];
  }
  if (typeof value.stage === "string" && /^[A-Za-z0-9 _./-]{1,64}$/.test(value.stage)) result.stage = value.stage;
  if (typeof value.build === "string" && /^V[\d.]+ [A-Za-z]{3} +\d{1,2} \d{4} [\d:]{8}$/.test(value.build)) result.build = value.build;
  if (typeof value.session_id === "string" && /^[a-f0-9]{16}$/.test(value.session_id)) result.session_id = value.session_id;
  if (typeof value.sha256 === "string" && /^[a-f0-9]{64}$/.test(value.sha256)) result.sha256 = value.sha256;
  return result;
}

function trace(row) {
  return { ...fields(row), first_error: row.first_error ? fields(row.first_error) : null };
}

function historyRows(fs, file) {
  const rows = [];
  try {
    if (fs.statSync(file).size > 1024 * 1024) return [];
    for (const line of fs.readFileSync(file, "utf8").split("\n").slice(-LIMIT - 1)) {
      if (!line) continue;
      try {
        const row = JSON.parse(line);
        const item = fields(row);
        if (!item.at_ms || !item.event) continue;
        if (row.trace) item.trace = trace(row.trace);
        rows.push(item);
      } catch { /* Skip a torn final line after a power loss. */ }
    }
  } catch { /* History may not exist yet. */ }
  return rows.slice(-LIMIT);
}

function createFirmwareHistory(fs, path, dataDir) {
  let job = 0, lastProgress = "";
  function record(evt) {
    if (evt.type === "log") return;
    if (evt.type === "started") {
      job = Date.now();
      lastProgress = "";
    }
    if (evt.type === "progress") {
      const bucket = evt.phase + "-" + Math.floor((evt.percent || 0) / 25);
      if (bucket === lastProgress) return;
      lastProgress = bucket;
    }
    /** @type {Record<string, any>} */
    const item = { ...fields(evt.info), ...fields(evt.details), ...fields(evt.display), ...fields(evt),
      event: evt.type, at_ms: Date.now(), job };
    if (evt.type === "error" && item.winerror == null) {
      const match = /\bWinError (\d{1,6})\b/.exec(evt.message || "");
      if (match) item.winerror = Number(match[1]);
    }
    try {
      const dir = dataDir();
      const file = path.join(dir, FILE);
      fs.mkdirSync(dir, { recursive: true });
      if (fs.existsSync(file) && fs.statSync(file).size > 128 * 1024) {
        fs.writeFileSync(file + ".tmp", historyRows(fs, file).slice(-96).map(row => JSON.stringify(row)).join("\n") + "\n");
        fs.renameSync(file + ".tmp", file);
      }
      fs.appendFileSync(file, JSON.stringify(item) + "\n", "utf8");
    } catch { /* A full or read-only disk cannot interrupt a firmware operation. */ }
    return job;
  }
  return { record };
}

function firmwareReport(fs, path, dir, appVersion, platform, device) {
  const firmware = historyRows(fs, path.join(dir, FILE));
  const screen = historyRows(fs, path.join(dir, "screen-history.jsonl"));
  const current = device ? { ...fields(device), ...fields(device.capabilities),
    display_trace: device.display_trace ? trace(device.display_trace) : null,
    last_display_trace: device.last_display_trace ? trace(device.last_display_trace) : null } : null;
  return { schema: 1, appVersion, platform, exported_at: new Date().toISOString(), current,
    timeline: [...firmware.map(row => ({ ...row, source: "firmware" })),
      ...screen.map(row => ({ ...row, source: "service" }))].sort((a, b) => a.at_ms - b.at_ms) };
}

// Summarize only the allow-listed trace. Never infer a successful write from
// progress, or associate an unrelated HID disconnect with a firmware job.
function firmwareActivity(timeline) {
  const jobs = new Map(), sessions = new Map(), checks = [];
  for (const row of timeline) {
    if (row.source === "service") {
      const id = row.session_id || row.at_ms;
      if (row.event === "connected") sessions.set(id, { build: row.build, version: row.version,
        dual: row.dual_active, serialized: row.dual_serialized });
      const session = sessions.get(id) || {};
      if (row.event === "quick_verify") {
        checks.push({ at_ms: row.at_ms, mode: "quick", phase: "display", version: row.version,
          build: session.build, dual: row.dual_active, serialized: session.serialized, code: row.code,
          first_ms: row.first_ms, observed_s: row.observed_s,
          outcome: row.state === "verified" && !row.code ? "verified" : "error" });
        continue;
      }
      const error = row.trace?.first_error || (row.event === "lost" ? row : null);
      if (error && !session.at_ms) {
        Object.assign(session, { at_ms: row.at_ms, mode: "screen", outcome: "error",
          phase: "display", stage: error.stage, code: error.kind || row.error_code, winerror: error.winerror,
          confirmed: row.trace?.confirmed, dual_confirmed: row.trace?.dual_confirmed });
        sessions.set(id, session);
      }
      if (session.at_ms && row.event === "lost") {
        session.lost = true;
        if (row.winerror !== session.winerror) session.disconnectError = row.winerror;
      }
      continue;
    }
    if (!row.job) continue;
    const job = jobs.get(row.job) || { id: row.job, outcome: "unknown" };
    job.at_ms = row.at_ms;
    if (row.event === "started") {
      job.mode = row.mode;
      if (row.rescue) job.rescue = true;
      job.version = row.targetVersion;
      job.baseline = row.restoreSource === "baseline";
      job.force = row.force;
    }
    if (row.build) job.build = row.build;
    if (row.event === "step") {
      job.step = row.step;
      job.phase = undefined;
    }
    if (row.event === "progress") job.phase = row.phase;
    if (row.event === "checkpoint") {
      job.checkpoint = row.phase;
      if (job.mode === "verify" && row.version) job.version = row.version;
    }
    if (row.event === "error" || row.event === "done") {
      job.code = row.code;
      job.winerror = row.winerror;
      job.version ??= row.patch_version;
      job.confirmed = row.confirmed;
      job.dual_confirmed = row.dual_confirmed;
      job.outcome = row.event === "error" ? "error"
        : ["cancelled", "awaiting_boot", "already_stock"].includes(row.mode) ? row.mode
        : ["patch", "already_latest", "verify"].includes(row.mode) && row.display_verified !== true ? "unverified"
        : row.display_verified ? "verified" : ["restore", "connected"].includes(row.mode) ? "done" : "unknown";
    }
    jobs.set(row.job, job);
  }
  return [...jobs.values(), ...sessions.values(), ...checks].filter(item => item.at_ms)
    .sort((a, b) => b.at_ms - a.at_ms).slice(0, 50);
}

module.exports = { createFirmwareHistory, firmwareReport, firmwareActivity };
