const free = document.body.classList.contains("free");
const byId = id => document.getElementById(id);
window.screenUpdate = frame => {
  if (!frame.feeds_reset && !Object.hasOwn(frame.feeds || {}, "storage.disk")) return;
  const data = frame.feeds?.["storage.disk"]?.value;
  const ratio = data ? (free ? data.free : data.used) / data.total : 0;
  byId("value").textContent = data ? (free ? data.free : ratio * 100).toFixed(1) : "—";
  byId("value").style.fontSize = byId("value").textContent.length > 5 ? "64px" : "94px";
  byId("unit").textContent = free ? data?.unit || "GiB" : "%";
  byId("bar").style.width = Math.round(ratio * 32) * 3.125 + "%";
  byId("detail").textContent = data
    ? "已用 " + data.used.toFixed(1) + " / " + data.total.toFixed(1) + " " + data.unit
    : "等待磁盘统计";
};
