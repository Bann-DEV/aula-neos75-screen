// Approvals originate in the desktop process. The renderer never receives the receipt.
const fs = require("node:fs");
const path = require("node:path");
const { randomBytes } = require("node:crypto");

async function confirmPlugin({ folder, id }, { dataDir, prompt, post }) {
  const install = typeof folder === "string" && !!folder;
  if (!install && !/^[a-z][a-z0-9_-]{0,47}$/.test(id)) return { error: "插件标识无效" };
  const spec = install ? await post("/api/plugins/inspect", { folder }) :
    await post("/api/plugins/" + id + "/review", {});
  if (spec.error) return { error: spec.error };
  const workers = spec.services.filter(s => s.runtime === "python");
  const managed = workers.length > 0;
  if (!install && !managed) return { error: "此插件无需后台运行" };
  const buttons = managed && install ? ["安装并启用", "仅安装", "取消"] :
    [install ? "安装" : "授权并启用", "取消"];
  const cancelId = buttons.length - 1;
  const source = install ? folder : spec.folder || path.join(dataDir, "plugins", spec.id);
  const detail = [
    spec.version + "  ·  " + (spec.pages.length ? spec.pages.length + " 张页面" : "后台服务"),
    managed && "后台程序：" + workers.map(s => s.name + " (" + s.entry + ")").join("、"),
    managed && "授权后，页面或快捷指令用到这些程序时才会运行。程序拥有你的系统用户权限，可以访问文件和网络。可随时停用或撤销授权。",
    install && spec.pages.length > 0 && "预览也会运行页面脚本。请仅安装可信来源的插件。",
    source,
  ].filter(Boolean).join("\n\n");
  const { response } = await prompt({
    type: managed ? "warning" : "question", title: "插件", detail, buttons, cancelId,
    defaultId: cancelId, noLink: true, message: (install ? "安装" : "允许运行") + "「" + spec.name + "」？",
  });
  if (response !== 0 && !(response === 1 && cancelId === 2)) return { canceled: true };
  if (install) {
    const result = await post("/api/plugins/install", { folder, digest: spec.digest });
    if (result.error) return { error: result.error };
  }
  const result = { id: spec.id, name: spec.name, installed: install, page: spec.pages[0]?.file.slice(0, -5), started: false };
  if (!managed || response !== 0) return result;
  const ticket = randomBytes(24).toString("hex");
  const dir = path.join(dataDir, "state");
  fs.mkdirSync(dir, { recursive: true });
  const receipt = path.join(dir, ".consent-" + ticket);
  fs.writeFileSync(receipt, JSON.stringify({ id: spec.id, digest: spec.digest, at: Date.now() / 1000 }),
    { flag: "wx", mode: 0o600 });
  try {
    const state = await post("/api/plugins/" + spec.id + "/authorize", { ticket });
    if (state.error) return { ...result, error: (install ? "已安装，启动失败：" : "") + state.error };
    return { ...result, started: state.state === "running" || state.state === "starting" };
  } finally {
    try { fs.unlinkSync(receipt); } catch { /* Usually already consumed by the service. */ }
  }
}

module.exports = { confirmPlugin };
