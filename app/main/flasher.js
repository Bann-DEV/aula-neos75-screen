// Built-in screen firmware flasher & offline Zadig controller (Windows/macOS).
// Extracted from app/main.js with dependency injection so both Electron and unit-test harnesses can drive it cleanly.
"use strict";

const ZADIG_URL = "https://zadig.akeo.ie/";
const LATEST_PATCH_VERSION = 6;
const LATEST_FLAGS = 255;
const LATEST_FLAGS2 = 0x43f;

/**
 * @param {object} deps
 * @param {typeof import("fs")} deps.fs
 * @param {typeof import("path")} deps.path
 * @param {typeof import("child_process").spawn} deps.spawn
 * @param {{ openExternal: (url: string) => Promise<void> }} deps.shell
 * @param {Pick<NodeJS.Process, "env" | "platform" | "kill">} deps.processObj
 * @param {string} deps.ROOT
 * @param {boolean} deps.PACKAGED
 * @param {boolean} deps.MAC
 * @param {boolean} deps.WINDOWS
 * @param {boolean} deps.FAKE
 * @param {string | null} deps.SHOTS
 * @param {() => string} deps.dataDir
 * @param {() => string} deps.pythonPath
 * @param {(active: boolean) => void} deps.onPowerProtection
 * @param {() => import("electron").BrowserWindow | null} deps.getWindow
 */
function createFlasher(deps) {
  const { fs, path, spawn, shell, processObj, ROOT, PACKAGED, WINDOWS, MAC, FAKE, SHOTS, dataDir, pythonPath, getWindow } = deps;

  const SUPPORTED_OS = WINDOWS || MAC;

  /** @type {import("child_process").ChildProcess | null} */
  let flasherProc = null;
  /** @type {import("child_process").ChildProcess | null} */
  let zadigProc = null;

  /** @type {FlasherState} */
  const flasherState = {
    active: false,
    writing: false,
    mode: null,
    step: 0,
    total: 6,
    title: "",
    prompt: null,
    progress: null,
    logs: [],
    lastResult: null,
  };

  function resolveFlasherPaths() {
    const script = PACKAGED
      ? path.join(ROOT, "flasher", "tools", "patch_screen.py")
      : path.join(ROOT, "tools", "patch_screen.py");
    const fwVenvPy = path.join(ROOT, "firmware", ".venv", WINDOWS ? "Scripts" : "bin", WINDOWS ? "python.exe" : "python");
    const py = PACKAGED ? pythonPath() : (fs.existsSync(fwVenvPy) ? fwVenvPy : pythonPath());
    const repoTc = path.join(ROOT, "firmware", "toolchain");
    const toolchain = !PACKAGED && fs.existsSync(path.join(repoTc, "bin", WINDOWS ? "arm-none-eabi-gcc.exe" : "arm-none-eabi-gcc"))
      ? repoTc
      : path.join(dataDir(), "toolchain");
    const prebuilt = PACKAGED
      ? path.join(ROOT, "flasher", "prebuilt")
      : path.join(ROOT, "firmware", "prebuilt");
    const zadig = PACKAGED
      ? path.join(ROOT, "flasher", "tools", "zadig-2.9.exe")
      : path.join(ROOT, "tools", "zadig-2.9.exe");
    const workTmp = path.join(dataDir(), "flasher_tmp");
    return { script, py, toolchain, prebuilt, zadig, workTmp };
  }

  /** @param {ReturnType<typeof resolveFlasherPaths>} paths */
  function flasherEnv(paths) {
    fs.mkdirSync(paths.workTmp, { recursive: true });
    return {
      ...processObj.env,
      PYTHONIOENCODING: "utf-8",
      PYTHONUTF8: "1",
      NEOS75_HOME: dataDir(),
      ...(WINDOWS || fs.existsSync(paths.toolchain) ? { NEOS75_TOOLCHAIN: paths.toolchain } : {}),
      NEOS75_WORK_TMP: paths.workTmp,
      ...(fs.existsSync(paths.prebuilt) ? { NEOS75_PREBUILT: paths.prebuilt } : {}),
      ...(WINDOWS && fs.existsSync(paths.zadig) ? { NEOS75_ZADIG: paths.zadig } : {}),
      ...(PACKAGED ? { NEOS75_ROOT: ROOT } : {}),
    };
  }

  /** @param {FlasherEvent} evt */
  function pushFlasherEvent(evt) {
    if (evt.type === "step") {
      flasherState.step = evt.step || 0;
      flasherState.total = evt.total || 6;
      flasherState.title = evt.title || "";
      flasherState.progress = null;
    } else if (evt.type === "progress") {
      flasherState.progress = { phase: evt.phase || "", percent: evt.percent || 0, detail: evt.detail || "" };
    } else if (evt.type === "prompt") {
      flasherState.prompt = /** @type {FlasherPrompt} */ (evt);
    } else if (evt.type === "log") {
      flasherState.logs.push(evt.text || "");
      if (flasherState.logs.length > 300) flasherState.logs.shift();
    } else if (evt.type === "done" || evt.type === "error") {
      flasherState.prompt = null;
      flasherState.writing = false;
      flasherState.lastResult = evt;
      deps.onPowerProtection(false);
    }
    const win = getWindow();
    if (win && !win.isDestroyed()) win.webContents.send("firmware-event", evt);
  }

  /** @returns {FlasherState} */
  function snapshotFlasherState() {
    return { ...flasherState, logs: flasherState.logs.slice(-120) };
  }

  function isFirmwareLockActive() {
    if (flasherProc || flasherState.active || flasherState.writing) return true;
    const silence = path.join(dataDir(), "reboot_silence.json");
    try {
      if (Number(JSON.parse(fs.readFileSync(silence, "utf8")).until) * 1000 > Date.now()) return true;
    } catch (error) {
      if (/** @type {NodeJS.ErrnoException} */ (error).code !== "ENOENT") return true;
    }
    const lockPath = path.join(dataDir(), "flashing.lock");
    if (!fs.existsSync(lockPath)) return false;
    try {
      const info = JSON.parse(fs.readFileSync(lockPath, "utf8"));
      const pid = Number(info && info.pid);
      if (!Number.isInteger(pid) || pid <= 0) return true;
      processObj.kill(pid, 0);
      return true;
    } catch (e) {
      const err = /** @type {NodeJS.ErrnoException} */ (e);
      return !!(err && err.code === "EPERM");
    }
  }

  /** @returns {Promise<FirmwareProbe>} */
  function probeFirmwareStatus() {
    const paths = resolveFlasherPaths();
    /** @returns {FirmwareProbe} */
    const makeBase = () => ({
      supported: SUPPORTED_OS && fs.existsSync(paths.script),
      supports_backup_free_restore: SUPPORTED_OS && fs.existsSync(paths.script),
      driver_mode: WINDOWS ? "winusb" : "native",
      zadig_needed: WINDOWS,
      fake: FAKE,
      platform: processObj.platform,
      scriptFound: fs.existsSync(paths.script),
      latest_patch_version: LATEST_PATCH_VERSION,
      latest_flags: LATEST_FLAGS,
      latest_flags2: LATEST_FLAGS2,
      state: snapshotFlasherState(),
    });
    if (!SUPPORTED_OS || !fs.existsSync(paths.script) || SHOTS || FAKE) {
      return Promise.resolve({
        ...makeBase(),
        supports_cloud_fallback: true,
        prebuilt_ready: false,
        patch_engine: "toolchain",
        zadig_bundled: false,
        toolchain_ready: false,
        backups: [],
        dfu_present: false,
        aula_hub_running: false,
        supported_targets: [
          { name: "factory_20260906_2318", build_string: "V1.0.3 Sep  6 2026 23:18:16", hw_verified: false },
          { name: "cloud_20260906_2047", build_string: "V1.0.3 Sep  6 2026 20:47:09", hw_verified: false },
          { name: "beta_20261111_0021", label: "2026-11 内测版", build_string: "V1.0.3 Nov 11 2026 00:21:02", cdn_ready: false, hw_verified: true },
        ],
      });
    }
    return new Promise(resolve => {
      const p = spawn(paths.py, ["-B", paths.script, "--probe-json"], {
        windowsHide: true,
        env: flasherEnv(paths),
        stdio: ["ignore", "pipe", "pipe"],
      });
      let out = "", err = "";
      const timer = setTimeout(() => { try { p.kill(); } catch { /* ignore */ } }, 10000);
      if (p.stdout) p.stdout.on("data", d => { out += d.toString("utf8"); });
      if (p.stderr) p.stderr.on("data", d => { err += d.toString("utf8"); });
      p.on("error", e => {
        clearTimeout(timer);
        resolve({ ...makeBase(), error: String(e.message || e), backups: [], supported_targets: [] });
      });
      p.on("exit", code => {
        clearTimeout(timer);
        if (code === 0) {
          try {
            const parsed = JSON.parse(out.trim());
            resolve({ ...makeBase(), ...parsed, state: snapshotFlasherState(), error: null });
            return;
          } catch (e) {
            const msg = e instanceof Error ? e.message : String(e);
            resolve({ ...makeBase(), error: `探测输出解析失败：${msg}`, backups: [], supported_targets: [] });
            return;
          }
        }
        resolve({ ...makeBase(), error: (err || out || `exit ${code}`).trim().slice(0, 400), backups: [], supported_targets: [] });
      });
    });
  }

  /**
   * @param {FirmwareStartOptions} opts
   * @returns {ActionResult}
   */
  function startFirmwareJob(opts) {
    if (!SUPPORTED_OS) return { ok: false, error: "刷写屏幕固件需要 Windows 或 macOS。" };
    if (FAKE) return { ok: false, error: "模拟设备模式下不执行真机刷写。" };
    if (flasherProc) return { ok: false, error: "已有刷写任务正在进行中。" };
    const mode = opts && opts.mode === "restore" ? "restore" : opts && opts.mode === "patch" ? "patch" : null;
    if (!mode) return { ok: false, error: "无效的刷写模式。" };
    const restoreSource = opts.restoreSource === undefined ? "auto" : opts.restoreSource;
    if (!["auto", "backup", "unpatch"].includes(restoreSource) || (mode !== "restore" && restoreSource !== "auto")) {
      return { ok: false, error: "无效的原厂固件恢复来源。" };
    }

    const paths = resolveFlasherPaths();
    if (!fs.existsSync(paths.script)) return { ok: false, error: `找不到刷写脚本：${paths.script}` };

    const cliArgs = ["-B", paths.script, "--gui-json"];
    if (mode === "restore") cliArgs.push("--restore", "--restore-source", restoreSource);
    if (opts && opts.force === true) cliArgs.push("--force");
    if (opts.backupDir != null && typeof opts.backupDir !== "string") {
      return { ok: false, error: "原厂备份目录必须是路径字符串。" };
    }
    if (opts.backupDir && opts.backupDir.trim()) {
      const bd = path.resolve(opts.backupDir.trim());
      try {
        if (bd.startsWith("-") || !fs.statSync(bd).isDirectory()) {
          return { ok: false, error: `指定路径不是原厂备份目录：${bd}` };
        }
      } catch {
        return { ok: false, error: `无法访问原厂备份目录：${bd}` };
      }
      cliArgs.push("--backup", bd);
    }

    Object.assign(flasherState, {
      active: true,
      writing: false,
      mode,
      step: 0,
      total: mode === "restore" ? 5 : 6,
      title: mode === "restore" ? "正在启动无损恢复流程…" : "正在启动一键刷写流程…",
      prompt: null,
      progress: null,
      logs: [],
      lastResult: null,
    });
    let proc;
    try {
      deps.onPowerProtection(true);
      pushFlasherEvent({ type: "started", mode, total: flasherState.total });
      proc = spawn(paths.py, cliArgs, {
        windowsHide: true,
        env: flasherEnv(paths),
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch (error) {
      flasherState.active = false;
      const message = error instanceof Error ? error.message : String(error);
      pushFlasherEvent({ type: "error", message });
      return { ok: false, error: message };
    }
    flasherProc = proc;
    let stdoutBuf = "";
    let stderrBuf = "";
    let gotTerminalEvent = false;

    if (proc.stdout) {
      proc.stdout.on("data", chunk => {
        stdoutBuf += chunk.toString("utf8");
        let nl;
        while ((nl = stdoutBuf.indexOf("\n")) >= 0) {
          const line = stdoutBuf.slice(0, nl).replace(/\r$/, "");
          stdoutBuf = stdoutBuf.slice(nl + 1);
          if (!line.trim()) continue;
          try {
            const evt = JSON.parse(line);
            if (evt && typeof evt === "object" && typeof evt.type === "string") {
              if (evt.type === "done" || evt.type === "error") gotTerminalEvent = true;
              pushFlasherEvent(evt);
              continue;
            }
          } catch { /* fall through to log */ }
          pushFlasherEvent({ type: "log", level: "info", text: line });
        }
      });
    }
    if (proc.stderr) {
      proc.stderr.on("data", chunk => {
        stderrBuf += chunk.toString("utf8");
        const lines = stderrBuf.split(/\r?\n/);
        stderrBuf = lines.pop() || "";
        for (const ln of lines) {
          if (ln.trim()) pushFlasherEvent({ type: "log", level: "warn", text: ln });
        }
      });
    }
    proc.on("error", e => {
      flasherProc = null;
      flasherState.active = false;
      flasherState.writing = false;
      flasherState.prompt = null;
      if (!gotTerminalEvent) pushFlasherEvent({ type: "error", message: `无法启动刷写进程：${e.message || e}` });
    });
    proc.on("exit", code => {
      if (stderrBuf.trim()) pushFlasherEvent({ type: "log", level: "warn", text: stderrBuf.trim() });
      flasherProc = null;
      flasherState.active = false;
      flasherState.writing = false;
      flasherState.prompt = null;
      if (!gotTerminalEvent) {
        if (code === 0) pushFlasherEvent({ type: "done", mode, summary: "操作已完成。" });
        else pushFlasherEvent({ type: "error", message: `刷写进程异常退出（code ${code}），请查看详细日志。` });
      }
    });
    return { ok: true };
  }

  /**
   * @param {string} id
   * @param {string} action
   * @returns {ActionResult}
   */
  function replyFirmwarePrompt(id, action) {
    if (!flasherProc || !flasherProc.stdin || !flasherState.prompt) return { ok: false, error: "当前没有等待确认的提示。" };
    if (typeof id !== "string" || id !== flasherState.prompt.id) return { ok: false, error: "提示序号已过期。" };
    const kind = flasherState.prompt.kind;
    const allowed = kind === "confirm_write" ? ["confirm", "cancel"] : ["continue", "cancel"];
    if (!allowed.includes(action)) return { ok: false, error: `无效的操作指令：${action}` };
    if (kind === "confirm_write" && action === "confirm") {
      flasherState.writing = true;
    }
    flasherState.prompt = null;
    try {
      flasherProc.stdin.write(JSON.stringify({ id, action }) + "\n", "utf8");
      return { ok: true };
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      return { ok: false, error: msg };
    }
  }

  /** @returns {ActionResult} */
  function cancelFirmwareJob() {
    if (!flasherProc) return { ok: true };
    if (flasherState.prompt) {
      return replyFirmwarePrompt(flasherState.prompt.id, "cancel");
    }
    if (flasherState.writing) {
      return { ok: false, error: "正在写入闪存或等待 20 秒重启静默期，为保护硬件无法强制终止，请等待当前步骤完成。" };
    }
    const proc = flasherProc;
    try {
      // Cooperative cancellation first so patch_screen.py exits cleanly through finally (resuming neos75d & removing lock).
      if (proc.stdin && !proc.stdin.destroyed) {
        proc.stdin.write(JSON.stringify({ type: "cancel" }) + "\n", "utf8");
        proc.stdin.end();
      }
      setTimeout(() => {
        if (flasherProc === proc && !flasherState.writing) {
          try { proc.kill(); } catch { /* ignore */ }
        }
      }, 3500);
      return { ok: true };
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      return { ok: false, error: msg };
    }
  }

  /** @returns {Promise<OpenZadigResult>} */
  function openZadigTool() {
    const paths = resolveFlasherPaths();
    if (!WINDOWS) return Promise.resolve({ ok: false, error: "当前平台使用原生 USB 驱动。" });
    if (!fs.existsSync(paths.zadig)) {
      return Promise.resolve(shell.openExternal(ZADIG_URL)).then(() => ({ ok: true, bundled: false }));
    }
    if (zadigProc) {
      return Promise.resolve({
        ok: false,
        bundled: true,
        busy: true,
        error: "内置驱动工具（Zadig）已在运行，请在弹出的窗口中完成 WinUSB 安装。",
      });
    }
    const psScript = [
      "try {",
      "  Start-Process -FilePath $env:NEOS75_ZADIG_EXE -WorkingDirectory $env:NEOS75_ZADIG_DIR -Wait -ErrorAction Stop",
      "  exit 0",
      "} catch {",
      "  if ($_.Exception.InnerException -and $_.Exception.InnerException.NativeErrorCode -eq 1223) { exit 1223 }",
      "  [Console]::Error.WriteLine($_.Exception.Message)",
      "  exit 1",
      "}",
    ].join("\n");
    return new Promise(resolve => {
      const proc = spawn("powershell.exe", ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", psScript], {
        windowsHide: true,
        env: {
          ...processObj.env,
          NEOS75_ZADIG_EXE: paths.zadig,
          NEOS75_ZADIG_DIR: path.dirname(paths.zadig),
        },
        stdio: ["ignore", "ignore", "pipe"],
      });
      zadigProc = proc;
      let err = "";
      if (proc.stderr) proc.stderr.on("data", d => { err += d.toString("utf8"); });
      proc.on("error", e => {
        if (zadigProc === proc) zadigProc = null;
        resolve({ ok: false, bundled: true, error: `无法启动内置 Zadig：${e.message || e}` });
      });
      proc.on("exit", code => {
        if (zadigProc === proc) zadigProc = null;
        if (code === 0) {
          resolve({ ok: true, bundled: true, exited: true });
        } else if (code === 1223) {
          resolve({ ok: false, bundled: true, canceled: true, error: "已取消管理员授权，可重新点击打开内置驱动工具。" });
        } else {
          resolve({ ok: false, bundled: true, error: (err.trim() || `内置 Zadig 启动失败（code ${code}）`).slice(0, 300) });
        }
      });
    });
  }

  return {
    flasherState,
    resolveFlasherPaths,
    snapshotFlasherState,
    isFirmwareLockActive,
    probeFirmwareStatus,
    startFirmwareJob,
    replyFirmwarePrompt,
    cancelFirmwareJob,
    openZadigTool,
  };
}

module.exports = { createFlasher, ZADIG_URL, LATEST_PATCH_VERSION, LATEST_FLAGS, LATEST_FLAGS2 };
