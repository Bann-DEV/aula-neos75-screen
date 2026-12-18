"use strict";

// Shared tab navigation for the cycle and the shortcut library.
const standbyPanel = (() => {
  function updateStatus() {
    const s = S.status;
    $("#rules-open").classList.toggle("enabled", !!s?.settings?.automation?.enabled);
    if ($("#rules-panel").classList.contains("hidden")) return;
    const errors = s?.runner?.standby?.errors || [];
    const notices = {missing:"页面已移除，请重新选择。", session:"等待桌面会话连接", display:"无法获取显示器状态。",
      brightness:"调光失败，正在重试。", render:"屏保加载失败，正在重试。"};
    $("#standby-state").textContent = notices[errors[0]] || "";
  }

  function open(show) {
    const rulesPanel = $("#rules-panel");
    if (show === !rulesPanel.classList.contains("hidden")) return;
    if (show && !S.status?.settings?.automation) { toast("请先连接屏幕服务", true); return; }
    $("#screen-add-menu").hidePopover();
    rulesPanel.closest(".view").classList.toggle("configuring-standby", show);
    rulesPanel.classList.toggle("hidden", !show);
    $("#screen-add").hidden = show;
    $("#rule-add").hidden = !show;
    if (show) {
      updateStatus();
      void screenRules.open();
    } else screenRules.close();
    for (const tab of $$(".screen-tabs [role=tab]")) {
      const active = (tab.id === "rules-open") === show;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active && document.activeElement?.closest(".screen-tabs")) tab.focus({preventScroll:true});
    }
    $("#views").scrollTop = 0;
  }

  function wire() {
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
  }
  return {wire, updateStatus, close:() => open(false)};
})();
