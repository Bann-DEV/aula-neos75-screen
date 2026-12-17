// Local preview never changes the device, its current slot, or the saved policy.
"use strict";
const standbyPanel = (() => {
  let draft, preview = "", timer;
  const panel = () => $("#standby-panel");
  const form = () => $("#standby-form");
  const field = key => form().elements.namedItem(key);
  const visible = () => !$("#rules-panel").classList.contains("hidden") && panel().open;
  const entry = () => draft.scene.startsWith("page:") ? draft.scene.slice(5) : field("scene").selectedOptions[0]?.dataset.page;
  const animated = () => ["rain", "aquarium"].includes(draft.scene);
  const drawing = (canvas, scene) => createScreenScene(canvas, scene, scene === "rain" ? draft.ink : draft.water, draft.clock);

  function sample(kind) {
    clearTimeout(timer);
    preview = kind;
    const canvas = $("#standby-canvas");
    const img = $("#standby-clock-image");
    $("#standby-sample").classList.toggle("hidden", !kind);
    $("#standby-preview").hidden = kind === "saver";
    $("#standby-dark").hidden = kind === "off";
    $("#standby-stop").hidden = !kind;
    img.classList.add("hidden");
    canvas.classList.add("hidden");
    $("#standby-preview-label").textContent = kind
      ? "本机预览 · " + (kind === "off" ? "息屏" : field("scene").selectedOptions[0].text) : "当前画面";
    if (!kind) return;
    if (kind === "off") return;
    if (!animated()) {
      img.src = previewUrl(entry(), "Page 7");
      img.classList.remove("hidden");
      return;
    }
    canvas.classList.remove("hidden");
    const picture = drawing(canvas, draft.scene);
    let last = performance.now();
    function advance() {
      if (document.hidden || !visible()) return;
      const now = performance.now();
      picture.advance(Math.min(.15, (now - last) / 1000));
      last = now;
      timer = setTimeout(advance, 100);
    }
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches) advance();
  }

  function updateStatus() {
    const s = S.status;
    $("#rules-open").classList.toggle("enabled", !!s?.settings?.automation?.enabled);
    if (!visible()) return;
    const runner = s?.runner;
    const errors = runner?.standby?.errors || [];
    const notices = {missing:"页面已移除，请重新选择。", session:"等待桌面会话连接", display:"无法获取显示器状态，可改用电脑锁定或无操作时间。",
      brightness:"调光失败，请检查屏幕连接。", render:"屏保加载失败，正在重试。"};
    const supported = s?.device?.capabilities?.live_backlight;
    $("#standby-state").textContent = errors.length ? notices[errors[0]] :
      supported === false && draft.mode !== "saver" ? "当前固件不支持调光，息屏时将显示黑色画面。" :
      runner?.visible === false ? "回到实时页面后生效。" : "";
    const added = S.pages.some(p => p.entry === entry() || (!draft.scene.startsWith("page:") && p.name === entry()));
    const full = S.pages.length >= 8;
    $("#standby-pin").disabled = added || full;
    $("#standby-pin").textContent = added ? "已加入循环" : full ? "循环已满" : "加入旋钮循环";
  }

  function draw() {
    const idle = draft.trigger === "idle";
    const trigger = {idle:"空闲", display:"显示器熄灭", lock:"电脑锁定", either:"锁定或熄屏"}[draft.trigger];
    const action = {saver:"显示屏保", off:"息屏", both:"先屏保再息屏"}[draft.mode];
    $("#standby-brief").textContent = draft.enabled ? trigger + " · " + action : "未启用";
    const saver = draft.mode !== "off", off = draft.mode !== "saver";
    if (idle && saver && off && draft.off_minutes <= draft.minutes) {
      draft.off_minutes = Math.min(60, draft.minutes + 5);
    }
    for (const [key,val] of Object.entries(draft)) {
      const input = field(key);
      if (!input) continue;
      if (input.type === "checkbox") input.checked = val;
      else input.value = val;
    }
    field("minutes").lastElementChild.disabled = idle && saver && off;
    for (const option of field("off_minutes").options) option.disabled = idle && saver && +option.value <= draft.minutes;
    const show = (key, yes) => field(key).closest(".standby-row").classList.toggle("hidden", !yes);
    show("minutes", idle && saver);
    show("off_minutes", idle && off);
    show("keep_media", idle);
    show("duration", !idle && saver && off);
    show("clock", draft.scene === "aquarium");
    show("water", draft.scene === "aquarium");
    show("ink", draft.scene === "rain");
    $("#standby-art").classList.toggle("hidden", !saver);
    $(".standby-gallery").classList.toggle("hidden", !animated());
    $("#standby-pin").classList.toggle("hidden", !saver);
    $("#standby-preview").classList.toggle("hidden", !saver);
    $("#standby-dark").classList.toggle("hidden", !off);
    const hints = {
      either:"锁定或熄屏时触发一次，亮屏并解锁后恢复。",
      lock:"电脑锁定时立即触发，解锁时恢复原页和亮度。",
      display:"显示器熄灭时触发，变暗时保持当前画面。",
      idle: saver && off ? "从最后一次操作起算，屏保播放 " + (draft.off_minutes - draft.minutes) + " 分钟后息屏。" :
        "按键、移动鼠标或转动旋钮即可恢复。"
    };
    $("#standby-hint").textContent = hints[draft.trigger] + (saver && !animated() ? "锁定期间隐藏此页，改为息屏。" : "");
    if (saver) for (const tile of $$(".standby-gallery button")) {
      tile.setAttribute("aria-pressed", String(tile.dataset.scene === draft.scene));
      drawing(tile.querySelector("canvas"), tile.dataset.scene);
    }
    if (preview) sample(preview === "off" && off ? "off" : saver ? "saver" : "off");
    updateStatus();
  }

  function open(show) {
    const rulesPanel = $("#rules-panel");
    if (show === !rulesPanel.classList.contains("hidden")) return;
    if (show) {
      const current = S.status?.settings?.standby;
      if (!current) { toast("请先连接屏幕服务", true); return; }
      draft ||= {...current};
      const picker = field("scene");
      for (const group of picker.querySelectorAll("optgroup")) group.remove();
      addPageChoices(picker, "page:", draft.scene);
    }
    sample("");
    $("#screen-add-menu").hidePopover();
    const view = panel().closest(".view");
    view.classList.toggle("configuring-standby", show);
    rulesPanel.classList.toggle("hidden", !show);
    $("#screen-add").hidden = show;
    $("#standby-save").hidden = !show;
    if (show) {
      draw();
      void screenRules.open(draft);
    }
    for (const tab of $$(".screen-tabs [role=tab]")) {
      const active = (tab.id === "rules-open") === show;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active && document.activeElement?.closest(".screen-tabs")) tab.focus({preventScroll:true});
    }
    $("#views").scrollTop = 0;
  }

  function wire() {
    for (const key of ["minutes","off_minutes","duration"]) {
      for (let n = 1; n <= 60; n++) field(key).add(new Option(n + " 分钟", String(n)));
    }
    panel().ontoggle = () => {
      panel().closest(".view").classList.toggle("previewing-saver", panel().open);
      if (panel().open && draft) draw();
      else sample("");
    };
    $("#cycle-tab").onclick = () => open(false);
    $("#rules-open").onclick = () => open(true);
    $(".screen-tabs").onkeydown = e => {
      if (!["ArrowLeft","ArrowRight","Home","End"].includes(e.key)) return;
      e.preventDefault();
      const tabs = $$(".screen-tabs [role=tab]");
      const index = tabs.findIndex(t => t.getAttribute("aria-selected") === "true");
      const next = e.key === "End" ? tabs.length - 1 : e.key === "Home" ? 0 :
        (index + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      tabs[next].click();
      tabs[next].focus();
    };
    $("#standby-stop").onclick = () => {
      const last = preview;
      sample("");
      $(last === "off" ? "#standby-dark" : "#standby-preview").focus({preventScroll:true});
    };
    for (const [id,kind] of [["#standby-preview","saver"],["#standby-dark","off"]]) {
      $(id).onclick = () => { sample(kind); $("#standby-stop").focus({preventScroll:true}); };
    }
    for (const tile of $$(".standby-gallery button")) tile.onclick = () => {
      draft.scene = tile.dataset.scene;
      draw();
      sample("saver");
    };
    form().onchange = e => {
      const input = e.target;
      draft[input.name] = input.type === "checkbox" ? input.checked :
        ["minutes","off_minutes","duration"].includes(input.name) ? +input.value : input.value;
      if (input.name === "enabled" && draft.enabled) screenRules.enable();
      if (draft.mode === "both" && draft.minutes >= 60) draft.minutes = 59;
      draw();
    };
    $("#standby-pin").onclick = async () => {
      const options = draft.scene === "aquarium" ? {water:draft.water,clock:draft.clock ? "1" : "0"} : {ink:draft.ink};
      const target = animated() ? joinEntry(entry(), options) : entry();
      $("#standby-pin").disabled = true;
      await setPagesFrom(api("POST","/api/pages/add",{entry:target}), "已加入旋钮循环");
      updateStatus();
    };
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) clearTimeout(timer);
      else if (preview) sample(preview);
    });
  }
  return {wire,updateStatus,close:() => { open(false); screenRules.close(); draft = undefined; panel().open = false; }};
})();
