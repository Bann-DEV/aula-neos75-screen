// Screen diagnostics & FAQ knowledge base (shared by renderer UI and Node unit tests).
"use strict";

/**
 * @typedef {{ id: string, label: string, primary?: boolean, action: "firmware" | "restart" | "start" | "log" | "settings" | "faq" | "copy_diag", faqId?: string }} DiagAction
 * @typedef {{
 *   code: string,
 *   severity: "accent" | "warn" | "err",
 *   badge: string,
 *   title: string,
 *   shortStatus: string,
 *   idleText: string,
 *   summary: string,
 *   steps: string[],
 *   faqId: string,
 *   rawError: string | null,
 *   model: string | null,
 *   actions: DiagAction[],
 * }} ScreenDiagnosis
 */

const LATEST_FIRMWARE_PATCH_VERSION = 6;
const LATEST_FIRMWARE_FLAGS = 255;
const LATEST_FIRMWARE_FLAGS2 = 0x43f;

function firmwareTarget(probe, info) {
  const latestVersion = Number(probe?.latest_patch_version || info?.latestFirmwarePatchVersion || LATEST_FIRMWARE_PATCH_VERSION);
  return {
    latestVersion,
    latestFlags: Number(probe?.latest_flags ?? info?.latestFirmwareFlags ?? LATEST_FIRMWARE_FLAGS),
    latestFlags2: latestVersion < 6 ? 0 : Number(probe?.latest_flags2 ?? info?.latestFirmwareFlags2 ?? LATEST_FIRMWARE_FLAGS2),
  };
}

/**
 * @typedef {{
 *   currentVersion: number,
 *   latestVersion: number,
 *   currentFlags: number | null,
 *   latestFlags: number,
 *   currentFlags2: number | null,
 *   latestFlags2: number,
 *   reason: "version" | "flags" | "base",
 *   build: string | null,
 *   targetBuild?: string | null,
 *   targetLabel?: string | null,
 * }} FirmwareUpgradeInfo
 */

function activeHidLabel(dual) {
  if (!dual.active) return "常规 HID";
  return dual.serialized ? "双通道 HID 兼容模式" : "双通道 HID";
}

function screenReconnectPaused(status) {
  return status?.runner?.state === "error" &&
    (status.runner.error_code || status.device?.error_code) === "SCREEN_UNSTABLE";
}

/**
 * Determine whether the connected realtime screen is running an older patched firmware
 * that can be upgraded in place to the latest bundled patch version.
 * Returns `null` when up to date, disconnected, stock (handled separately), or in fake mode.
 * @param {any} status
 * @param {any} [probe]
 * @param {any} [info]
 * @returns {FirmwareUpgradeInfo | null}
 */
function getFirmwareUpgradeInfo(status, probe, info) {
  if (!status || status.service?.fake || probe?.fake || probe?.dfu_present || screenReconnectPaused(status)) return null;
  const d = status.device || {};
  if (d.state !== "connected" || d.realtime !== true) return null;
  const caps = d.capabilities || {};
  const currentVersion = caps.patch_version;
  const target = firmwareTarget(probe, info);
  // Never recommend downgrading a newer installation, even for a different stock base.
  if (!Number.isInteger(currentVersion) || currentVersion <= 0 || currentVersion > target.latestVersion) return null;
  const currentFlags = Number.isInteger(caps.flags) && caps.flags >= 0 ? caps.flags : null;
  const currentFlags2 = Number.isInteger(caps.flags2) && caps.flags2 >= 0 ? caps.flags2 : null;
  const base = firmwareBaseUpdate(d.build, probe);
  const details = { ...target, currentVersion, currentFlags, currentFlags2, build: d.build ? String(d.build) : null, ...base };
  if (currentVersion < target.latestVersion) return { ...details, reason: "version" };
  // Mirror the flasher's exact extension mask for this release. A host-side
  // fallback to single HID does not mean the firmware needs another flash.
  if (((currentFlags ?? 0) & target.latestFlags) !== target.latestFlags
      || (target.latestFlags2 && currentFlags2 !== target.latestFlags2)) {
    return { ...details, reason: "flags" };
  }
  return base ? { ...details, reason: "base" } : null;
}

// The GUI may preview only the official target enabled by this flasher.
function firmwareBaseUpdate(build, probe) {
  const up = probe?.upgrade_target;
  const normalize = value => String(value || "").trim().replace(/\s+/g, " ");
  if (!normalize(build) || !normalize(up?.build_string) || normalize(build) === normalize(up.build_string)) return null;
  return { targetBuild: String(up.build_string), targetLabel: up.label || null };
}

/**
 * Detect whether the status indicates a stock (non-realtime) screen firmware.
 * Handles both current services (`state === "connected", realtime === false`) and
 * older services (`state === "error"` with `"stock firmware"` error text).
 * @param {any} status
 */
function isStockScreenStatus(status) {
  if (!status || status.service?.fake || screenReconnectPaused(status)) return false;
  const d = status.device || {};
  if (d.realtime === true || (d.state !== "connected" && d.state !== "error")) return false;
  const r = status.runner || {};
  if (r.error_code === "STOCK_FIRMWARE" || d.error_code === "STOCK_FIRMWARE") return true;
  if (d.realtime === false && (d.state === "connected" || (d.state === "error" && Boolean(d.build || d.model)))) return true;
  const raw = String(r.error || d.error || "");
  return /stock firmware|realtime display unavailable|原厂固件/i.test(raw);
}

/**
 * Classify the current screen / runner status into a structured, actionable Chinese diagnosis.
 * Returns `null` when everything is healthy, stopped normally, or running in fake demo mode.
 * @param {any} status
 * @returns {ScreenDiagnosis | null}
 */
function diagnoseScreenIssue(status) {
  if (!status || (status.service && status.service.fake)) return null;
  const d = status.device || {};
  const r = status.runner || {};
  const model = d.model ? String(d.model) : null;
  const modelNote = model ? `（已识别硬件型号 ${model}，这是屏幕型号，并非报错代码）` : "";
  const rawError = (r.error || d.error) ? String(r.error || d.error) : null;
  const code = String(r.error_code || d.error_code || "");

  if (screenReconnectPaused(status)) {
    return {
      code: "SCREEN_UNSTABLE",
      severity: "warn",
      badge: "已暂停自动重连",
      title: "屏幕启动后反复断开",
      shortStatus: "连接不稳定，已暂停自动重连",
      idleText: "请在「屏幕固件」中验证显示",
      summary: "请保持供电，待屏幕稳定后手动验证显示。验证会启动当前页面，不刷写固件。",
      steps: [],
      faqId: "reboot-wait",
      rawError,
      model,
      actions: [
        { id: "diag-fw", label: "前往屏幕固件", action: "firmware", primary: true },
        { id: "diag-log", label: "查看日志", action: "log" },
      ],
    };
  }

  // 1. Stock firmware: USB screen is healthy, just needs our realtime patch to unlock Page 7-14.
  if (isStockScreenStatus(status)) {
    return {
      code: "STOCK_FIRMWARE",
      severity: "accent",
      badge: "需解锁实时固件",
      title: "当前屏幕为原厂固件，尚未解锁实时页面",
      shortStatus: "原厂固件（未解锁实时显示）",
      idleText: "原厂固件 · 点右侧“去一键刷入”解锁实时页",
      summary: `电脑已正常识别到键盘屏幕${modelNote}。原厂固件不支持电脑实时推送 Page 7–14，一键刷入本项目实时屏幕固件即可解锁（自动备份原厂，随时无损还原）。`,
      steps: [
        "先彻底退出官方 Aula Hub（含右下角系统托盘图标），避免占用屏幕通信。",
        "点击「去一键刷入 →」按界面提示完成刷写，请保持连接，等待自动验证。",
        "如暂不想刷固件，仍可正常使用改键、旋钮、宏、灯光与「写入离线 Page 5」。",
      ],
      faqId: "zg06",
      rawError,
      model,
      actions: [
        { id: "btn-goto-firmware", label: "去一键刷入 →", primary: true, action: "firmware" },
        { id: "diag-faq", label: "为什么提示 ZG06 / 原厂？", action: "faq", faqId: "zg06" },
      ],
    };
  }

  // Healthy or deliberately stopped/idle without error: no diagnostic card needed.
  if (r.state === "running") return null;
  if ((r.state === "stopped" || r.state === "stopping") && !rawError && d.state !== "error") return null;
  if (r.state === "starting" && !rawError && d.state !== "error") return null;

  // 2. The service may extend the boot wait after a failed first connection.
  if (code === "SCREEN_BOOTING" || (rawError && /开机动画|handshake not ready|正在启动/i.test(rawError))) {
    const waiting = code === "SCREEN_BOOTING" && r.error ? String(r.error) : "正在等待屏幕启动稳定…";
    return {
      code: "SCREEN_BOOTING",
      severity: "warn",
      badge: "开机就绪中",
      title: "正在等待键盘屏幕启动",
      shortStatus: waiting,
      idleText: waiting,
      summary: "请保持 USB 连接，屏幕启动稳定后会自动连接。",
      steps: [],
      faqId: "reboot-wait",
      rawError,
      model,
      actions: [
        { id: "diag-faq", label: "了解 20 秒静默保护期", action: "faq", faqId: "reboot-wait" },
        { id: "diag-log", label: "查看日志", action: "log" },
      ],
    };
  }

  // 3. Screen absent or disconnected (most commonly 2.4G/BT mode or unplugged cable).
  if (code === "SCREEN_DRIVER_MISMATCH" && d.state === "absent") {
    return {
      code, severity: "err", badge: "驱动异常", title: "请恢复屏幕的 USB 输入设备驱动",
      shortStatus: "屏幕驱动异常", idleText: "等待恢复屏幕驱动",
      summary: "Windows 识别到了屏幕，但当前驱动让应用和 Aula Hub 都无法访问它。无需重刷固件。",
      steps: [
        "退出 Aula Hub，点击「一键救砖」并确认系统授权。",
        "若自动修复失败，请查看手动恢复步骤。",
      ],
      faqId: "screen-driver", rawError, model,
      actions: [
        { id: "diag-fw", label: "前往一键救砖", action: "firmware", primary: true },
        { id: "diag-faq", label: "手动恢复", action: "faq", faqId: "screen-driver" },
        { id: "diag-copy", label: "复制诊断信息", action: "copy_diag" },
      ],
    };
  }
  if (code === "DEVICE_ABSENT" || code === "DEVICE_LOST" || d.state === "absent") {
    const lost = code === "DEVICE_LOST" || (rawError && /已断开|disconnected/i.test(rawError));
    return {
      code: lost ? "DEVICE_LOST" : "DEVICE_ABSENT",
      severity: "warn",
      badge: lost ? "连接已断开" : "未检测到有线屏幕",
      title: lost ? "键盘屏幕连接已断开，正在等待自动重连" : "未找到键盘屏幕（请用 USB 数据线直连）",
      shortStatus: lost ? "屏幕已断开，等待重连" : "未找到有线屏幕",
      idleText: lost ? "屏幕已断开 · 接回 USB 后自动重连" : "未找到屏幕 · 请用 USB 数据线直连",
      summary: "键盘屏幕仅在 USB 有线直连模式下对电脑可见；2.4G 接收器与蓝牙模式只能改键/调灯，无法实时推送屏幕画面（离线 Page 5 不受影响）。",
      steps: [
        "确认键盘已用 USB 数据线直连电脑，且键盘开关切至有线模式。",
        "若正在使用 USB 分线器 / 扩展坞供电不足，请改插电脑主板直连 USB 口。",
        "如果刚才插拔了键盘，等待约 20 秒开机动画结束后会自动恢复显示。",
      ],
      faqId: "wireless",
      rawError,
      model,
      actions: [
        { id: "diag-restart", label: "立即重试", primary: true, action: "restart" },
        { id: "diag-faq", label: "有线 / 2.4G / 蓝牙区别", action: "faq", faqId: "wireless" },
      ],
    };
  }

  // 4. Headless browser missing (Edge / Chrome not installed).
  if (code === "BROWSER_MISSING" || (rawError && /no browser to render pages/i.test(rawError))) {
    return {
      code: "BROWSER_MISSING",
      severity: "err",
      badge: "缺少渲染浏览器",
      title: "本机未找到用于渲染屏幕页面的 Chrome / Edge",
      shortStatus: "未找到 Chrome 或 Edge 浏览器",
      idleText: "渲染器不可用 · 请查看排障步骤",
      summary: `键盘屏幕连接正常${modelNote}。服务已尝试使用系统浏览器渲染页面，未找到可用程序。`,
      steps: [
        "桌面版请点击「重启显示」。独立运行后台服务时，请安装 Edge 或 Chrome（macOS 亦支持 Brave / Chromium）。",
        "安装完成后无需重装本软件，直接点击下方「重启显示」即可。",
      ],
      faqId: "browser",
      rawError,
      model,
      actions: [
        { id: "diag-restart", label: "重启显示", primary: true, action: "restart" },
        { id: "diag-faq", label: "查看浏览器排障说明", action: "faq", faqId: "browser" },
        { id: "diag-log", label: "查看日志", action: "log" },
      ],
    };
  }

  // 5. Headless browser crashed / blocked by AV / DevTools timeout.
  if (code === "BROWSER_FAILED" || (rawError && /browser exited|DevTools|browser connection|CDPError/i.test(rawError))) {
    return {
      code: "BROWSER_FAILED",
      severity: "err",
      badge: "页面渲染异常",
      title: "后台渲染浏览器启动或通信失败",
      shortStatus: "后台浏览器启动/渲染失败",
      idleText: "后台渲染异常 · 请查看右侧排障步骤",
      summary: `后台渲染页面时出错${modelNote}。请打开日志确认是页面脚本、渲染进程还是连接发生了错误。`,
      steps: [
        "桌面版可重新打开应用以重建内置渲染器。独立使用系统浏览器时，请检查其后台进程能否启动。",
        "点击「重启显示」重试；若持续失败，可先移除最近新导入的自定义 HTML 页面测试。",
        "仍无法解决时点「复制诊断信息」，附在反馈里即可快速定位。",
      ],
      faqId: "browser",
      rawError,
      model,
      actions: [
        { id: "diag-restart", label: "重启显示", primary: true, action: "restart" },
        { id: "diag-copy", label: "复制诊断信息", action: "copy_diag" },
        { id: "diag-log", label: "查看日志", action: "log" },
        { id: "diag-faq", label: "查看排障 Q&A", action: "faq", faqId: "browser" },
      ],
    };
  }

  // 6. Screen HID timeout / protocol error (most often Aula Hub contention or stale USB link).
  if (code === "SCREEN_TIMEOUT" || code === "SCREEN_PROTOCOL"
      || (rawError && /no reply to|ProtocolError|Timeout|refused/i.test(rawError))) {
    return {
      code: code === "SCREEN_PROTOCOL" ? "SCREEN_PROTOCOL" : "SCREEN_TIMEOUT",
      severity: "err",
      badge: "屏幕通信超时",
      title: "与键盘屏幕通信超时或被其他程序占用",
      shortStatus: "屏幕通信超时（请检查是否开着 Aula Hub）",
      idleText: "屏幕通信超时 · 请先退出 Aula Hub 后重试",
      summary: `电脑已找到屏幕${modelNote}，但实时指令没有收到预期回复。最常见原因是官方 Aula Hub 在后台抢占了屏幕接口，或 USB 链路不稳定。`,
      steps: [
        "优先检查电脑右下角系统托盘，彻底退出官方 Aula Hub 或其他会访问键盘屏幕的程序。",
        "在「屏幕固件」中点击「验证显示」，等待自动重连并验证当前画面。",
        "若仍失败，展开「更新与诊断记录」，复制异常摘要或导出诊断记录。",
      ],
      faqId: "aula-hub",
      rawError,
      model,
      actions: [
        { id: "diag-restart", label: "重启显示", primary: true, action: "restart" },
        { id: "diag-fw", label: "检查屏幕固件", action: "firmware" },
        { id: "diag-faq", label: "Aula Hub 冲突说明", action: "faq", faqId: "aula-hub" },
        { id: "diag-copy", label: "复制诊断信息", action: "copy_diag" },
      ],
    };
  }

  // 7. Page selection / missing custom page file error.
  if (code === "PAGE_CONFIG" || (rawError && /unknown widget|no pages|No such file|找不到/i.test(rawError))) {
    return {
      code: "PAGE_CONFIG",
      severity: "err",
      badge: "页面配置异常",
      title: "旋钮循环中存在缺失或无效的页面",
      shortStatus: "旋钮页面配置缺失或无效",
      idleText: "页面配置有缺失 · 请清理失效页面后重试",
      summary: "当前旋钮页面列表中引用了已删除或无法读取的页面文件，导致渲染器无法启动。",
      steps: [
        "检查下方「旋钮循环」中标有「找不到」的卡片，点击卡片右上角 × 将其移除。",
        "如该页面位于外部目录，请到「应用设置 → 额外页面文件夹」确认路径是否仍存在。",
      ],
      faqId: "zg06",
      rawError,
      model,
      actions: [
        { id: "diag-restart", label: "重启显示", primary: true, action: "restart" },
        { id: "diag-settings", label: "打开应用设置", action: "settings" },
        { id: "diag-log", label: "查看日志", action: "log" },
      ],
    };
  }

  // 8. Generic fallback for any other error.
  if (d.state === "error" || r.state === "error" || rawError) {
    return {
      code: code || "UNKNOWN",
      severity: "err",
      badge: "显示遇到异常",
      title: "实时屏幕显示遇到异常",
      shortStatus: "显示异常（请查看排障提示）",
      idleText: "显示遇到异常 · 请查看右侧排障提示",
      summary: `已尝试连接屏幕${modelNote}，但启动实时显示时发生未预期错误。可先尝试重启显示，或展开下方技术详情并复制诊断信息用于排查。`,
      steps: [
        "确认已彻底退出官方 Aula Hub，且键盘通过 USB 数据线直连电脑。",
        "点击「重启显示」；若仍复现，可前往「常见 Q&A」对照排查或点击「复制诊断信息」反馈。",
      ],
      faqId: "zg06",
      rawError,
      model,
      actions: [
        { id: "diag-restart", label: "重启显示", primary: true, action: "restart" },
        { id: "diag-copy", label: "复制诊断信息", action: "copy_diag" },
        { id: "diag-log", label: "查看日志", action: "log" },
        { id: "diag-faq", label: "查看常见 Q&A", action: "faq", faqId: "zg06" },
      ],
    };
  }

  return null;
}

/** @type {Array<{ id: string, label: string }>} */
const FAQ_CATEGORIES = [
  { id: "all", label: "全部" },
  { id: "error", label: "报错与连接" },
  { id: "firmware", label: "屏幕固件" },
  { id: "screen", label: "页面与动图" },
  { id: "keyboard", label: "改键与旋钮" },
  { id: "platform", label: "平台与反馈" },
];

/**
 * @typedef {{
 *   id: string,
 *   category: string,
 *   tag: string,
 *   question: string,
 *   keywords: string[],
 *   lead: string,
 *   points: string[],
 *   actions?: Array<{ label: string, view?: string, action?: "copy_diag" }>,
 * }} FaqItem
 */

/** @type {FaqItem[]} */
const FAQ_ITEMS = [
  {
    id: "zg06",
    category: "error",
    tag: "最常见",
    question: "为什么界面提示「出错 ZG06_2.31_V2.0」或一直显示「原厂固件」？",
    keywords: ["zg06", "zg06_2.31_v2.0", "出错", "显示出错", "错误码", "stock firmware", "realtime", "原厂固件", "不能显示"],
    lead: "ZG06_2.31_V2.0 是 AULA Neos75 屏幕芯片的硬件型号名称，不是错误代码。能读出这个型号说明你的 USB 数据线和屏幕硬件连接都是正常的。",
    points: [
      "最常见原因（90%）：键盘屏幕还是原厂固件，尚未解锁 Page 7–14 实时显示。直接去左侧「屏幕固件」点击「一键刷入实时屏幕固件」即可（先退出官方 Aula Hub）。",
      "曾经刷过但又变回原厂：用官方 Aula Hub 升级/恢复过屏幕固件会覆盖掉实时补丁，在「屏幕固件」里重新刷入一次即可。",
      "已经刷过实时固件但依然报错：请检查后台渲染器是否正常启动，以及官方 Aula Hub 是否仍在占用接口。打开「日志」看带 runner error 的那一行即可准确判断。",
    ],
    actions: [
      { label: "前往屏幕固件 →", view: "firmware" },
      { label: "查看日志", view: "log" },
    ],
  },
  {
    id: "wireless",
    category: "error",
    tag: "连接方式",
    question: "2.4G 接收器或蓝牙模式下，为什么找不到屏幕或不能改键？",
    keywords: ["2.4g", "蓝牙", "无线", "有线", "usb", "未找到键盘屏幕", "没找到", "看不到屏幕", "不能改键"],
    lead: "Neos75 内部有键盘主控与屏幕 MCU 两颗独立芯片，不同连接方式开放的通道不同：",
    points: [
      "USB 有线直连：全部功能可用（改键 / 宏 / 灯光 / 性能 + 实时屏幕 Page 7–14 + 写入离线 Page 5 + 刷写屏幕固件）。",
      "2.4G 无线接收器：支持改键、宏、高级键、灯光、性能设置；但电脑看不到屏幕芯片，无法实时推送 Page 7–14 或刷固件。已写入键盘的离线 Page 5 动图/图片仍可正常循环播放。",
      "蓝牙模式：不开放 VIA 改键协议也看不到屏幕芯片，但之前通过有线/2.4G 写入键盘的改键、灯光、宏以及离线 Page 5 都会照常生效。",
    ],
    actions: [
      { label: "查看设备与备份", view: "device" },
    ],
  },
  {
    id: "aula-hub",
    category: "error",
    tag: "软件冲突",
    question: "同时开着官方 Aula Hub 会怎样？一定要卸载官方驱动吗？",
    keywords: ["aula hub", "官方驱动", "冲突", "占用", "超时", "timeout", "卸载", "双开"],
    lead: "不需要卸载官方 Aula Hub，但不要与本软件同时运行。",
    points: [
      "屏幕 HID 接口同一时刻只能由一个程序稳定通信；如果官方 Aula Hub 在系统托盘常驻，可能导致画面卡顿、指令超时或刷固件时无法切换 DFU。",
      "使用本软件的实时屏幕、写入 Page 5 或刷写/还原屏幕固件前，请先右键电脑右下角托盘里的 Aula Hub 图标选择完全退出。",
      "如果想临时换回 Aula Hub 使用，在「屏幕页面」点「停止显示」即可释放设备。",
    ],
  },
  {
    id: "flash-safe",
    category: "firmware",
    tag: "固件安全",
    question: "刷入实时屏幕固件会变砖吗？以后还能还原原厂固件吗？",
    keywords: ["变砖", "刷机", "刷固件", "还原", "恢复原厂", "备份", "bootloader", "安全", "保修"],
    lead: "刷写前会检查固件并备份。遇到异常时，先在「屏幕固件」点「一键救砖」。",
    points: [
      "只擦写 App 区（0x08000–0x7EFFF），绝不触碰 Bootloader 与 Config 配置扇区；写入前会核验官方原厂固件 SHA-256，遇到未适配的新版本会只读备份后安全中止，绝不盲刷。",
      "首次刷写会自动在 ~/Tools/aula_neos75_backup 保存完整原厂备份，并在写入后逐字节回读校验。",
      "「屏幕固件 → 一键救砖」会先检查驱动并等待重连。如需主动恢复原厂，可在「高级选项 → 救砖方式」选择原机备份或官方基准。",
    ],
    actions: [
      { label: "前往屏幕固件 →", view: "firmware" },
    ],
  },
  {
    id: "zadig",
    category: "firmware",
    tag: "DFU 驱动",
    question: "第 3 步白屏，键盘还能打字，怎么一键救砖？",
    keywords: ["zadig", "winusb", "dfu", "驱动", "5542:1000", "安装驱动", "刷写失败", "第三步", "有线", "白屏"],
    lead: "键盘和屏幕各有一颗主控。屏幕切换到升级模式时可能白屏，电脑也可能响起 USB 提示音，打字不受影响。",
    points: [
      "写入期间请保持连接。若写入结束后仍处于升级模式，点「验证显示」等待自动重连，无需重复刷写。",
      "Windows 下可在白屏时打开设备管理器，查看新增设备的「属性 → 详细信息 → 硬件 ID」。屏幕升级接口为 VID_5542&PID_1000，代码 28 表示缺少驱动。",
      "Windows 会在需要时请求授权，为升级口配置系统自带的 WinUSB。无需手动选择设备或安装外部工具。",
      "升级停止后点「一键救砖」，保持供电等待约 3 分钟。能正常启动就不刷写，写入原厂固件前会再次确认。",
      "若仍超时，请在「屏幕固件」中展开「更新与诊断记录」，导出诊断记录并附上白屏期间的设备状态。",
    ],
    actions: [
      { label: "前往屏幕固件 →", view: "firmware" },
    ],
  },
  {
    id: "screen-driver",
    category: "error",
    tag: "Windows 驱动",
    question: "用过 Zadig 后，应用和 Aula Hub 都找不到屏幕，怎样恢复屏幕驱动？",
    keywords: ["WinUSB", "HidUsb", "5542:0001", "USB 输入设备", "误装", "回退", "驱动异常"],
    lead: "先结束升级并退出 Zadig 和 Aula Hub，在「屏幕固件」点「一键救砖」。若无法自动修复，再按下方步骤操作。",
    points: [
      "按 Win + X 打开设备管理器。在 AULA-Neos75 Screen 的「属性 → 详细信息」核对硬件 ID 为 USB\\VID_5542&PID_0001，不含 MI_。不要操作 5542:1000 或 1EA7:4884。",
      "查看同一页的「服务」。如果已经是 HidUsb，请停止操作。只有确认误装 WinUSB 或 libusb 驱动时，才在「驱动程序」中点「回退驱动程序」。",
      "若无法回退，选「更新驱动程序 → 浏览我的电脑以查找驱动程序 → 让我从计算机上的可用驱动程序列表中选取」。保留「显示兼容硬件」，选微软的「USB 输入设备」。找不到就停下，不要强制安装。",
      "恢复后重插数据线，等待约 20 秒，再单独打开一个软件验证。仍未恢复时，请反馈硬件 ID、服务和设备状态。",
    ],
  },
  {
    id: "reboot-wait",
    category: "error",
    tag: "重连等待",
    question: "刚插拔键盘或刚刷完固件，为什么提示“等待开机动画 / 20 秒”？",
    keywords: ["20秒", "20 秒", "开机动画", "等待设备", "静默", "重连", "黑屏", "重启"],
    lead: "Neos75 屏幕芯片上电重启后，原厂引导和开机动画大约需要 15–20 秒才能完全就绪。",
    points: [
      "在屏幕还没走完开机动画时发送高频 HID 数据容易导致握手失败，因此软件主动等待约 20 秒后再建立连接，这是正常的保护机制。",
      "期间请保持 USB 线连接、不要反复拔插，倒计时结束后会自动点亮实时页面。",
    ],
  },
  {
    id: "browser",
    category: "error",
    tag: "渲染依赖",
    question: "已经刷了实时固件，为什么提示缺少浏览器或后台渲染失败？",
    keywords: ["browser", "chrome", "edge", "cdp", "devtools", "杀毒", "拦截", "预览失败", "渲染失败", "白屏"],
    lead: "自定义 HTML 页面（时钟、系统监控、频谱、磁带等）在桌面端通过内置 Electron 渲染为 480×360 画面。独立服务可使用系统浏览器。",
    points: [
      "Windows 10/11 默认自带 Microsoft Edge；如使用了精简版系统删除了 Edge 且未装 Chrome，安装任意一个后点击「重启显示」即可。",
      "若提示 browser exited / DevTools 超时，请检查杀毒软件、火绒或企业终端防护是否拦截了 msedge.exe / chrome.exe 的无头启动参数，将本软件加入信任区后重试。",
      "仅使用本地静态图片或本地 GIF/WebP/APNG 的「图片 / 动图 / 视频」页面会直接走本地内存解码，不依赖浏览器也能流畅播放。",
    ],
    actions: [
      { label: "查看日志", view: "log" },
    ],
  },
  {
    id: "page5-vs-live",
    category: "screen",
    tag: "离线 vs 实时",
    question: "「添加到旋钮（Page 7–14）」和「存入 Page 5（离线）」有什么区别？",
    keywords: ["page 5", "page5", "离线", "动图", "gif", "视频", "mp4", "page 7", "区别", "断开电脑"],
    lead: "两种方式各有适用场景，可以同时搭配使用：",
    points: [
      "添加到旋钮（Page 7–14，实时模式）：480×360 全分辨率、支持时钟/监控/频谱/任意自定义 HTML 和长视频，纯 RAM 运行零闪存磨损；需要键盘 USB 有线连着电脑且本软件在后台运行。",
      "存入 Page 5（离线模式）：自动适配当前固件分辨率（新版 480×360 全屏 / 旧版 320×320），将静图或 2–256 帧动图/短视频持久写入键盘外置闪存，覆盖原厂 Page 5。写入后即便关掉软件、拔掉电脑或切到 2.4G / 蓝牙无线，屏幕仍能离线循环播放。",
      "注意：在「屏幕页面」中直接把图片/GIF/视频拖到原厂 Page 5 缩略图上，即可快速打开离线写入弹窗。",
    ],
    actions: [
      { label: "前往屏幕页面 →", view: "screen" },
    ],
  },
  {
    id: "flash-wear",
    category: "screen",
    tag: "硬件寿命",
    question: "长时间开着动态监控、音频频谱或动图，会损耗屏幕闪存寿命吗？",
    keywords: ["闪存", "寿命", "磨损", "写入", "ram", "内存", "烧屏", "发热"],
    lead: "不会。Page 7–14 的全部实时画面均在屏幕芯片 RAM 中运行，日常使用零闪存写入。",
    points: [
      "本项目的实时协议仅通过 USB 推送增量局部帧、硬件纯色填充或实时背光指令到芯片 RAM，不触碰外置或内置 Flash；切换自定义页时也在 RAM 中瞬切。",
      "实时亮度调节（含 0% 息屏）同样只在内存中生效，切回原厂页、退出软件或断连后会自动恢复键盘原厂亮度。",
      "只有当你主动点击「写入离线 Page 5」或执行「屏幕固件刷写 / 还原」时才会写入闪存。",
    ],
  },
  {
    id: "knob-cycle",
    category: "keyboard",
    tag: "旋钮与切页",
    question: "怎么把键盘屏幕切到自定义页面？电脑端旋钮动作在无线下能用吗？",
    keywords: ["旋钮", "切页", "page 7", "电脑端", "键盘端", "无线", "不生效", "原厂页"],
    lead: "转动右侧屏幕旋钮依次经过原厂 Page 1–6，继续转动就会进入你的 Page 7–14。",
    points: [
      "桌面端「旋钮」里分为两种动作：「键盘端」直接写进键盘芯片，换电脑、关掉本软件、蓝牙/2.4G 下全部有效；「电脑端」由本软件在后台监听并触发（打开程序、按住转动、组合键等），需要保持应用在托盘运行。",
      "在「电脑端」动作中，音量旋钮和两颗旋钮的按下动作在有线与 2.4G 下均可用；屏幕旋钮的「转动接管」依赖实时屏幕协议，需 USB 有线连接并刷入实时固件。",
      "在「应用设置」中保持开启「关闭窗口时隐藏到托盘」和「开机时启动」，关窗后屏幕与电脑端旋钮都会在后台持续工作。",
    ],
    actions: [
      { label: "前往旋钮设置 →", view: "knobs" },
      { label: "前往应用设置", view: "settings" },
    ],
  },
  {
    id: "macos",
    category: "platform",
    tag: "macOS 说明",
    question: "macOS 支持哪些功能？首次打开提示“已损坏 / 无法验证开发者”怎么办？",
    keywords: ["mac", "macos", "苹果", "已损坏", "开发者", "xattr", "频谱", "刷固件"],
    lead: "Apple Silicon（M 系列）macOS 已支持键盘改键/宏/灯光/性能配置以及全部 480×360 实时屏幕页面与自定义 HTML。",
    points: [
      "开源安装包未使用商业苹果签名，首次拖入「应用程序」后若系统提示无法打开，在终端执行一次：xattr -cr /Applications/Neos75Screen.app 即可正常启动。",
      "桌面版内置 Electron 离屏渲染器。系统监控可显示 Apple Silicon GPU 利用率和热状态；温度取决于设备公开的传感器。",
      "「屏幕固件」使用原生免驱 USB DFU。支持的补丁可在没有本机备份时无损还原，写入前会校验原厂镜像摘要。",
      "macOS 14.2 起可用 Core Audio Tap 显示 24 段频谱。曲目信息支持已运行的 Apple Music / Spotify，其他播放器可通过 POST /api/media/now-playing 上报。",
      "双旋钮默认仅在本机映射。若音量仍随自定义动作变化，可在「旋钮」启用可还原的 VIA 增强模式。在「应用设置 → macOS 系统权限」或页面提示栏点「开启权限」，会弹出置顶权限引导窗，可直接把应用图标拖入系统设置列表并实时检测生效；更新版本后若系统设置开关开着但仍显示未授权，需先选中旧项点左下角「-」移除再重新拖入。",
    ],
    actions: [{ label: "前往应用设置", view: "settings" }],
  },
  {
    id: "report-bug",
    category: "platform",
    tag: "问题反馈",
    question: "按上面排查后还是没解决，怎么快速提供信息给开发者定位？",
    keywords: ["反馈", "issue", "日志", "诊断", "bug", "求助", "报错", "截图"],
    lead: "点击下方「复制诊断信息」即可一键汇总应用版本、系统平台、屏幕连接状态、错误码与最近日志，不会包含你的隐私文件。",
    points: [
      "复制后直接粘贴到 GitHub Issue 或交流群，并简单说明你当前用的是有线 / 2.4G / 蓝牙以及是否开着 Aula Hub。",
      "如果是屏幕固件刷写阶段提示未适配的新版本，请附带「屏幕固件」里的构建串与只读日志，方便尽快完成新版本适配。",
    ],
    actions: [
      { label: "一键复制诊断信息", action: "copy_diag" },
      { label: "查看完整日志", view: "log" },
    ],
  },
];

/**
 * Filter FAQ items by category and free-text query (case-insensitive substring over question, lead, points, keywords, tag).
 * @param {string} query
 * @param {string} category
 * @returns {FaqItem[]}
 */
function filterFaqItems(query, category = "all") {
  const cat = category || "all";
  const q = String(query || "").trim().toLowerCase();
  const terms = q ? q.split(/\s+/).filter(Boolean) : [];
  return FAQ_ITEMS.filter(item => {
    if (cat !== "all" && item.category !== cat) return false;
    if (!terms.length) return true;
    const haystack = [item.id, item.tag, item.question, item.lead, ...item.points, ...item.keywords].join(" ").toLowerCase();
    return terms.every(t => haystack.includes(t));
  });
}

/**
 * Build a concise, copy-ready Chinese/plain-text diagnostic summary for bug reports.
 * @param {{ info?: any, appSettings?: any, status?: any, logs?: Array<{ time?: number, message?: string }>, kbError?: string | null, kbState?: any, platform?: string }} ctx
 */
function buildDiagnosticReport(ctx) {
  const info = (ctx && ctx.info) || {};
  const appSettings = (ctx && ctx.appSettings) || null;
  const st = (ctx && ctx.status) || {};
  const d = st.device || {};
  const r = st.runner || {};
  const diag = diagnoseScreenIssue(st);
  const channel = (appSettings && appSettings.updateChannel) || info.updateChannel || null;
  const channelLabel = channel === "beta"
    ? `测试版${appSettings && appSettings.updateChannelAuto ? "（随安装包自动）" : ""}`
    : (channel === "stable" ? "正式版" : null);
  const lines = [
    "=== Neos75 屏幕诊断信息 ===",
    `应用版本: ${info.version || "unknown"}${channelLabel ? ` | 更新通道: ${channelLabel}` : ""}`,
    `平台: ${ctx && ctx.platform ? ctx.platform : "unknown"}`,
    `模拟模式: ${st.service && st.service.fake ? "是 (--fake)" : "否"}`,
    `设备状态: ${d.state || "—"} | 型号: ${d.model || "—"} | 构建: ${d.build || "—"} | 实时协议: ${d.realtime === true ? "已解锁" : d.realtime === false ? "原厂固件(false)" : "未知"}`,
    `运行状态: ${r.state || "—"} | 错误码: ${r.error_code || d.error_code || "无"} | 帧数: ${r.frames ?? 0}`,
  ];
  if (diag) {
    lines.push(`自动诊断: [${diag.code}] ${diag.title}`);
  }
  if (d.capabilities?.patch_version) {
    lines.push(`屏幕补丁 V${d.capabilities.patch_version} · ${d.capabilities.dual_hid ? "支持双通道 HID" : "常规 HID"}`);
    if (d.capabilities.dual_hid && d.dual_hid) {
      lines.push(`当前使用${activeHidLabel(d.dual_hid)} · 双通道已显示 ${d.dual_hid.frames ?? 0} 帧`);
      if (d.dual_hid.error) lines.push(`双通道回退原因 · ${d.dual_hid.error}`);
    }
  }
  if (st.render_backend) lines.push(`渲染后端: ${st.render_backend}`);
  const providers = st.providers;
  if (providers?.audio) lines.push(`音频: ${providers.audio.backend || "—"} | 状态: ${providers.audio.state || "—"}`);
  if (providers?.media) lines.push(`媒体来源: ${providers.media.app || providers.media.source || "—"} | 状态: ${providers.media.state || "—"}`);
  if (typeof providers?.mac_helper_ready === "boolean")
    lines.push(`macOS Helper: ${providers.mac_helper_ready ? "已就绪" : "未就绪"}`);
  if (r.error) lines.push(`运行器错误: ${r.error}`);
  if (d.error && d.error !== r.error) lines.push(`设备错误: ${d.error}`);
  if (ctx && ctx.kbState) {
    lines.push(`键盘 VIA: 已连接 (${ctx.kbState.connection || "unknown"}, 协议 ${ctx.kbState.protocol || "?"})`);
  } else if (ctx && ctx.kbError) {
    lines.push(`键盘 VIA: 未连接 (${ctx.kbError})`);
  }
  const logs = Array.isArray(ctx && ctx.logs) ? ctx.logs.slice(-30) : [];
  if (logs.length) {
    lines.push("--- 最近日志 ---");
    for (const entry of logs) {
      const t = entry && entry.time ? new Date(entry.time * 1000).toTimeString().slice(0, 8) : "--:--:--";
      lines.push(`${t} ${entry && entry.message ? entry.message : ""}`);
    }
  }
  return lines.join("\n");
}
