// Local preview never changes the device, its current slot, or the saved policy.
"use strict";
const standbyPanel = (() => {
  let draft, original, preview = "", timer;
  const panel = () => $("#standby-panel");
  const form = () => $("#standby-form");
  const field = key => form().elements.namedItem(key);
  const visible = () => !panel().classList.contains("hidden");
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
      img.src = previewUrl("neos_" + draft.scene, "Page 7");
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
    $("#standby-open").classList.toggle("enabled", !!s?.settings?.standby?.enabled);
    if (!visible()) return;
    const runner = s?.runner;
    const errors = runner?.standby?.errors || [];
    const notices = {session:"等待桌面会话连接", display:"无法获取显示器状态，可改用电脑锁定或无操作时间。",
      brightness:"调光失败，请检查屏幕连接。", render:"屏保加载失败，正在重试。"};
    const supported = s?.device?.capabilities?.live_backlight;
    $("#standby-state").textContent = errors.length ? notices[errors[0]] :
      supported === false && draft.mode !== "saver" ? "当前固件不支持调光，息屏时将显示黑色画面。" :
      runner?.visible === false ? "回到实时页面后生效。" : "";
    const added = S.pages.some(p => splitEntry(p.entry).name === "neos_" + draft.scene);
    const full = S.pages.length >= 8;
    $("#standby-pin").disabled = added || full;
    $("#standby-pin").textContent = added ? "已加入循环" : full ? "循环已满" : "加入旋钮循环";
  }

  function draw() {
    const idle = draft.trigger === "idle";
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
    $("#standby-pin").classList.toggle("hidden", !saver || !animated());
    $("#standby-preview").classList.toggle("hidden", !saver);
    $("#standby-dark").classList.toggle("hidden", !off);
    const hints = {
      either:"锁定或熄屏时触发一次，亮屏并解锁后恢复。",
      lock:"电脑锁定时立即触发，解锁时恢复原页和亮度。",
      display:"显示器熄灭时触发，变暗时保持当前画面。",
      idle: saver && off ? "从最后一次操作起算，屏保播放 " + (draft.off_minutes - draft.minutes) + " 分钟后息屏。" :
        "按键、移动鼠标或转动旋钮即可恢复。"
    };
    $("#standby-hint").textContent = hints[draft.trigger] + (saver && !animated() ? "锁定期间隐藏时钟页，改为息屏。" : "");
    if (saver) for (const tile of $$(".standby-gallery button")) {
      tile.setAttribute("aria-pressed", String(tile.dataset.scene === draft.scene));
      drawing(tile.querySelector("canvas"), tile.dataset.scene);
    }
    if (preview) sample(preview === "off" && off ? "off" : saver ? "saver" : "off");
    updateStatus();
  }

  function open(show) {
    if (show === visible()) return;
    if (show) {
      const current = S.status?.settings?.standby;
      if (!current) { toast("请先连接支持屏保的屏幕服务", true); return; }
      // Keep local edits when switching tabs. Re-read the service after a save or leaving this view.
      if (!draft || Object.keys(draft).every(key => draft[key] === original[key])) {
        original = {...current};
        draft = {...current};
      }
    }
    sample("");
    $("#screen-add-menu").hidePopover();
    panel().classList.toggle("hidden", !show);
    panel().closest(".view").classList.toggle("configuring-standby", show);
    $("#screen-add").hidden = show;
    $("#standby-save").hidden = !show;
    for (const tab of $$(".screen-tabs [role=tab]")) {
      const active = (tab.id === "standby-open") === show;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
    }
    if (show) draw();
    $("#views").scrollTop = 0;
  }

  function wire() {
    for (const key of ["minutes","off_minutes","duration"]) {
      for (let n = 1; n <= 60; n++) field(key).add(new Option(n + " 分钟", String(n)));
    }
    $("#standby-open").onclick = () => open(true);
    $("#cycle-tab").onclick = () => open(false);
    $(".screen-tabs").onkeydown = e => {
      if (!["ArrowLeft","ArrowRight","Home","End"].includes(e.key)) return;
      e.preventDefault();
      open(e.key === "End" || (e.key !== "Home" && !visible()));
      $(".screen-tabs [aria-selected=true]").focus();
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
      if (draft.mode === "both" && draft.minutes >= 60) draft.minutes = 59;
      draw();
    };
    form().onsubmit = async e => {
      e.preventDefault();
      $("#standby-save").disabled = true;
      try {
        const settings = await act(() => api("PUT", "/api/settings", {standby:{...draft}}), "已保存屏保与息屏设置");
        if (settings) {
          S.status.settings = settings;
          original = {...settings.standby};
          sample("");
          updateStatus();
        }
      } finally { $("#standby-save").disabled = false; }
    };
    $("#standby-pin").onclick = async () => {
      const options = draft.scene === "aquarium" ? {water:draft.water,clock:draft.clock ? "1" : "0"} : {ink:draft.ink};
      const entry = joinEntry("neos_" + draft.scene, options);
      $("#standby-pin").disabled = true;
      await setPagesFrom(api("POST","/api/pages/add",{entry}), "已加入旋钮循环");
      updateStatus();
    };
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) clearTimeout(timer);
      else if (preview) sample(preview);
    });
  }
  return {wire,updateStatus,close:() => { if (visible()) open(false); draft = original = undefined; }};
})();
