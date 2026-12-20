"use strict";

/**
 * @typedef {{
 *   title: string,
 *   desc: string,
 *   path: string,
 *   steps: string[],
 *   showDrag: boolean,
 * }} GuideCopy
 */

/** @type {Record<PrivacyPane, GuideCopy>} */
const GUIDE_COPY = {
  accessibility: {
    title: "开启「辅助功能」",
    desc: "用于发送自定义旋钮快捷键，以及按需拦截系统媒体键。",
    path: "系统设置 → 隐私与安全性 → 辅助功能",
    steps: [
      "在左侧「系统设置」列表中找到 Neos75 屏幕 并打开开关。",
      "若列表中没有，把下方图标拖入列表；更新版本后若开关开着仍未生效，先选中旧项点左下角「-」移除再拖入。",
    ],
    showDrag: true,
  },
  input_monitoring: {
    title: "开启「输入监控」",
    desc: "用于识别音量旋钮旋转以及双旋钮的按下手势映射。",
    path: "系统设置 → 隐私与安全性 → 输入监控",
    steps: [
      "在左侧「系统设置」列表中找到 Neos75 屏幕 并打开开关。",
      "若列表中没有，把下方图标拖入列表；更新版本后若开关开着仍未生效，先选中旧项点左下角「-」移除再拖入。",
    ],
    showDrag: true,
  },
  audio_capture: {
    title: "开启「系统音频采集」",
    desc: "用于采集系统输出音频，供需要实时音频数据的页面使用。",
    path: "系统设置 → 隐私与安全性 → 屏幕与系统音频录制",
    steps: [
      "在「仅系统音频录制」栏中找到 Neos75 屏幕 并打开开关（无需勾选屏幕录制）。",
      "若列表中没有，把下方图标拖入该栏；更新版本后若开关开着仍未生效，先选中旧项点「-」移除再拖入。",
    ],
    showDrag: true,
  },
  automation: {
    title: "开启「自动化」",
    desc: "用于从正在运行的 Apple Music 或 Spotify 读取曲目信息。",
    path: "系统设置 → 隐私与安全性 → 自动化",
    steps: [
      "展开「Neos75 屏幕」，勾选你需要同步曲目的 Apple Music 或 Spotify。",
      "若没有对应条目，先打开播放器，再点击「开启权限」。",
    ],
    showDrag: false,
  },
};

const DARK_THEMES = new Set(["hades", "selene"]);

/** @type {MacGuideState | null} */
let currentState = null;

/** @param {string} id */
function byId(id) {
  return document.getElementById(id);
}

/** @param {MacGuideState | null} state */
function renderGuide(state) {
  if (!state) return;
  currentState = state;
  const theme = state.theme || "hades";
  document.documentElement.dataset.theme = theme;
  document.documentElement.dataset.uiStyle = state.uiStyle || "glass";
  const scheme = DARK_THEMES.has(theme) ? "dark" : "light";
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.setAttribute("content", scheme);

  const copy = GUIDE_COPY[state.pane] || GUIDE_COPY.accessibility;
  byId("g-title").textContent = copy.title;
  byId("g-desc").textContent = copy.desc;
  byId("g-pane-path").textContent = copy.path;

  const stepsEl = byId("g-steps");
  stepsEl.replaceChildren(...copy.steps.map((text, idx) => {
    const li = document.createElement("li");
    const num = document.createElement("span");
    num.className = "step-num";
    num.textContent = String(idx + 1);
    const body = document.createElement("span");
    body.textContent = text;
    li.append(num, body);
    return li;
  }));

  renderSystemMedia(state);

  const dragCard = byId("g-drag-card");
  const revealBtn = byId("g-reveal");
  if (!copy.showDrag) {
    dragCard.classList.add("hidden");
    revealBtn.classList.add("hidden");
  } else {
    dragCard.classList.remove("hidden");
    revealBtn.classList.toggle("hidden", !state.bundlePath);
    dragCard.draggable = Boolean(state.canDrag);
    dragCard.classList.toggle("disabled", !state.canDrag);
    byId("g-drag-title").textContent = state.appName || "Neos75 屏幕";
    byId("g-drag-sub").textContent = state.canDrag
      ? "按住此处，直接拖入左侧「系统设置」列表"
      : "开发模式：请点左下角或在「应用程序」中选择 Neos75 屏幕";
  }

  const statusBox = byId("g-status");
  const statusText = byId("g-status-text");
  const relaunchBtn = byId("g-relaunch");
  const doneBtn = byId("g-done");

  statusBox.classList.remove("ok", "warn");
  relaunchBtn.classList.add("hidden");
  if (state.granted) {
    statusBox.classList.add("ok");
    statusText.textContent = "已授权生效，即将自动关闭…";
    doneBtn.className = "pill primary";
    doneBtn.textContent = "完成";
  } else if (state.mismatch) {
    statusBox.classList.add("warn");
    statusText.textContent = "检测到主程序已授权但后台助手未生效：请先点「-」移除旧项再拖入，或重启应用。";
    relaunchBtn.classList.remove("hidden");
    doneBtn.className = "pill";
    doneBtn.textContent = "稍后";
  } else if (state.staleAfterDrag) {
    statusBox.classList.add("warn");
    statusText.textContent = "拖入后仍未生效：更新版本后直接拖入不会覆盖旧记录，请先在列表中选中「Neos75 屏幕」点「-」移除，再重新拖入。";
    doneBtn.className = "pill";
    doneBtn.textContent = "稍后";
  } else {
    statusText.textContent = state.pane === "automation"
      ? "勾选播放器后即可自动生效"
      : state.pane === "audio_capture" ? "开启后，回到对应页面即可生效"
      : "正在监听授权状态，打开开关后会自动生效…";
    doneBtn.className = "pill";
    doneBtn.textContent = "稍后";
  }
}

/** @param {MacGuideState} state */
function renderSystemMedia(state) {
  const card = byId("g-alt");
  const desc = byId("g-alt-desc");
  const button = /** @type {HTMLButtonElement | null} */ (byId("g-alt-enable"));
  if (!card || !desc || !button) return;
  const installed = state.systemMedia?.installed === true;
  card.classList.toggle("hidden", state.pane !== "automation" || installed);
  if (state.pane !== "automation" || installed) return;
  desc.textContent = "一次启用即可读取所有播放器，不必逐个勾选。";
  button.disabled = false;
  button.textContent = "一键启用";
  button.onclick = () => {
    button.disabled = true;
    button.textContent = "正在启用…";
    const pending = window.neosGuide?.enableSystemMedia?.();
    if (!pending) {
      button.disabled = false;
      button.textContent = "一键启用";
      return;
    }
    void pending.then(result => {
      if (result.ok) {
        desc.textContent = "已启用，可直接读取所有播放器的曲目信息。";
        button.textContent = "已启用";
        return;
      }
      desc.textContent = result.error || "启用失败，请稍后重试。";
      button.disabled = false;
      button.textContent = "重试";
    }).catch(() => {
      desc.textContent = "启用失败，请稍后重试。";
      button.disabled = false;
      button.textContent = "重试";
    });
  };
}

const dragCardEl = byId("g-drag-card");
dragCardEl.addEventListener("dragstart", event => {
  event.preventDefault();
  if (currentState?.canDrag) {
    window.neosGuide?.startAppDrag();
  }
});

byId("g-close").addEventListener("click", () => { void window.neosGuide?.close(); });
byId("g-done").addEventListener("click", () => { void window.neosGuide?.close(); });
byId("g-open-settings").addEventListener("click", () => {
  void window.neosGuide?.openSettings(currentState?.pane || "accessibility");
});
byId("g-reveal").addEventListener("click", () => { void window.neosGuide?.revealApp(); });
byId("g-relaunch").addEventListener("click", () => { void window.neosGuide?.relaunch(); });

window.neosGuide?.onState(state => { renderGuide(state); });
void window.neosGuide?.getState().then(state => { renderGuide(state); });
