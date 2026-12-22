// Mount each applicable control independently. Only trusted pages get native media controls.
const pageServices = (() => {
  const mounted = new Map();
  const states = new Map();
  const requests = new Map();
  const row = (...children) => {
    const r = el("div", "ps-row");
    r.append(...children);
    return r;
  };
  function button(label, handler, style = "") {
    const b = el("button", "pill " + style, label);
    b.type = "button";
    b.onclick = async () => {
      b.disabled = true;
      try { await handler(); }
      catch (error) { toast(errMessage(error), true); }
      finally { b.disabled = false; }
    };
    return b;
  }
  function field(tag, label) {
    const input = el(tag, "field");
    input.setAttribute("aria-label", label);
    return input;
  }
  function option(value, label) {
    const o = el("option", "", label);
    o.value = value;
    return o;
  }
  function update(type, state) {
    requests.delete(type);
    states.set(type, state);
    for (const item of mounted.values()) if (item.type === type) item.paint(state);
    if (type === "radio") background();
  }
  async function refresh(type) {
    if (!S.base || requests.has(type)) return;
    const key = {};
    requests.set(type, key);
    try {
      const state = await api("GET", "/api/" + type);
      if (requests.get(type) === key) update(type, state);
    } catch {
      if (requests.get(type) !== key) return;
      requests.delete(type);
      if (type === "plugins" && mounted.has("plugin-list") && !states.has("plugins")) {
        $("#plugin-list").replaceChildren(row(el("span", "dim", "暂时无法读取插件"),
          button("重试", () => refresh("plugins"))));
      }
    }
  }
  const radioAction = async (action, params = {}) => {
    update("radio", await api("POST", "/api/radio/action", { action, params }));
  };
  function background() {
    const host = $("#radio-background");
    const state = states.get("radio");
    if (!host) return;
    const show = !!state?.playing && !mounted.has("screen-service/radio");
    host.hidden = !show;
    if (!show) return;
    const label = el("span", "ps-fill", state.station.name);
    host.replaceChildren(el("i", "ps-live"), label,
      button("暂停电台", () => radioAction("pause"), "ghost"));
  }

  function radio(box, compact) {
    const station = field("select", "收听电台");
    const play = button("播放", () => radioAction("toggle"), "primary");
    const status = el("span", "ps-status");
    const volume = el("input", "bl-slider");
    volume.type = "range";
    volume.setAttribute("aria-label", "电台音量");
    const level = el("span", "ps-level");
    volume.oninput = () => { level.textContent = volume.value + "%"; };
    volume.onchange = () => act(() => radioAction("set_volume", { volume: Number(volume.value) }));
    station.onchange = () => act(() => radioAction("select", { id: station.value, play: true }));
    const mute = button("静音", () => radioAction("toggle_mute"), "ghost ps-mute");
    const transport = row(button("上一台", () => radioAction("prev")), play,
      button("下一台", () => radioAction("next")), status);
    box.append(station, compact ? row(status, volume, level) : transport);
    if (!compact) box.append(row(mute, volume, level));
    const more = el("details", "ps-more");
    const add = el("textarea", "field");
    add.rows = 2;
    add.placeholder = "粘贴电台直链或 M3U 列表";
    add.setAttribute("aria-label", "电台地址或播放列表");
    const query = field("input", "搜索电台");
    query.placeholder = "电台名或城市";
    const results = el("div", "ps-results");
    const search = button("搜索", async () => {
      if (!query.value.trim()) return query.focus();
      results.textContent = "正在搜索…";
      try {
        const res = await api("GET", "/api/radio/search?limit=8&q=" + encodeURIComponent(query.value.trim()));
        results.replaceChildren(...res.stations.map(s => row(el("span", "ps-fill", s.name),
          button("收藏", async () => {
            const data = await api("POST", "/api/radio/stations", s);
            update("radio", data.radio);
            toast("已收藏 " + s.name);
          }, "ghost"))));
        if (!res.stations.length) results.textContent = "没有找到电台，试试其他关键词";
      } catch { results.textContent = "搜索暂不可用，可以直接导入电台地址"; }
    });
    query.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); search.click(); } };
    const remove = button("移除当前电台", async () => {
      const id = station.value;
      if (!window.confirm("从列表中移除当前电台？")) return;
      update("radio", await api("DELETE", "/api/radio/stations/" + encodeURIComponent(id)));
    }, "danger ghost");
    const probe = button("检查连接", async () => {
      const data = await api("POST", "/api/radio/probe", { id: station.value });
      toast(data.ok ? "已连接 · " + data.latency_ms + " 毫秒" : "当前电台无法连接", !data.ok);
    }, "ghost");
    const keep = el("input");
    keep.type = "checkbox";
    keep.onchange = () => act(() => api("PUT", "/api/capabilities/radio", {keep_playing: keep.checked}));
    const keepLabel = el("label", "ps-check");
    keepLabel.append(keep, "切页后继续播放");
    const noise = el("input");
    noise.type = "checkbox";
    noise.onchange = () => act(() => api("PUT", "/api/capabilities/radio", {white_noise: noise.checked}));
    const noiseLabel = el("label", "ps-check");
    noiseLabel.append(noise, "调台音效");
    more.append(el("summary", "", "管理电台"), row(query, search), results, add,
      row(button("导入", async () => {
        if (!add.value.trim()) return add.focus();
        const data = await api("POST", "/api/radio/import-m3u", { text: add.value });
        update("radio", data.radio);
        add.value = "";
        toast(data.added ? "已导入 " + data.added + " 个电台" : "没有新增电台");
      }), probe, remove), row(keepLabel, noiseLabel));
    box.append(more);
    let listKey = "";
    return state => {
      const key = JSON.stringify(state.stations);
      if (listKey !== key) {
        station.replaceChildren(...state.stations.map(s => option(s.id, s.name + " · " + s.group)));
        listKey = key;
      }
      station.value = state.station.id;
      const offline = !state.enabled || state.in_cycle === false;
      for (const control of [station, mute, volume, ...transport.querySelectorAll("button")]) control.disabled = offline;
      play.textContent = state.playing ? "暂停" : "播放";
      mute.textContent = state.muted ? "取消静音" : "静音";
      status.textContent = !state.enabled ? "已停用" : offline ? "加入旋钮后可播放" :
        state.error || (state.playing ? state.status === "playing" ? "直播中" : "连接中…" : "已暂停");
      status.classList.toggle("is-error", !!state.error);
      if (document.activeElement !== volume) {
        volume.value = String(state.volume);
        level.textContent = state.volume + "%";
      }
      keep.checked = state.keep_playing;
      noise.checked = state.white_noise;
      remove.hidden = state.station.builtin || state.stations.length === 1;
    };
  }

  function pip(box) {
    const mode = field("select", "采集方式");
    mode.append(option("auto_pip", "自动识别画中画小窗"), option("window", "指定窗口"), option("screen", "指定屏幕"));
    const source = field("select", "投屏来源");
    const status = el("span", "ps-status");
    let sources = [], armed = false, lastId = null;
    const scan = button("刷新", async () => {
      const kind = mode.value;
      source.replaceChildren(option("", "正在查找…"));
      const list = await window.neos.pipRefreshSources();
      if (mode.value !== kind) return;
      sources = list.filter(s => s.kind === kind);
      source.replaceChildren(option("", sources.length ? "请选择来源" : "未找到来源，请检查录屏权限"),
        ...sources.map(s => option(s.id, s.name)));
    });
    const picker = row(source, scan);
    const toggle = button("开始投屏", async () => {
      const target = sources.find(s => s.id === source.value && s.kind === mode.value);
      if (!armed && mode.value !== "auto_pip" && !target) {
        source.focus();
        return toast("请先选择投屏来源");
      }
      const changes = armed ? { armed: false } : {
        armed: true, mode: mode.value, source_id: target?.id, source_name: target?.name,
      };
      update("pip", await api("PUT", "/api/pip", changes));
    }, "primary");
    mode.onchange = () => {
      picker.hidden = mode.value === "auto_pip";
      sources = [];
      source.replaceChildren();
      if (!picker.hidden) scan.click();
    };
    picker.hidden = true;
    box.append(mode, picker, row(toggle, status));
    return state => {
      if (lastId !== state.capture_id || armed !== state.armed) {
        mode.value = state.mode;
        picker.hidden = state.mode === "auto_pip";
        if (state.source_id) source.replaceChildren(option(state.source_id, state.source_name));
        else source.replaceChildren(option("", "请刷新并选择来源"));
        sources = [];
        lastId = state.capture_id;
      }
      armed = state.armed;
      toggle.disabled = !state.enabled || state.in_cycle === false;
      mode.disabled = source.disabled = scan.disabled = armed || toggle.disabled;
      scan.hidden = armed;
      toggle.textContent = armed ? "停止投屏" : "开始投屏";
      toggle.classList.toggle("primary", !armed);
      status.classList.toggle("is-error", !!state.error);
      status.textContent = !state.enabled ? "已停用" : toggle.disabled ? "加入旋钮后可投屏" :
        state.error || (!armed ? "仅在此页显示时采集" : !state.visible ? "切到此页后开始采集" :
        state.streaming ? "正在投屏" : state.mode === "auto_pip" ? "等待画中画小窗" : "正在连接…");
    };
  }

  function disconnect(id) {
    return button("解除配对", async () => {
      if (!window.confirm("解除配对后，原程序将无法继续同步此页面。")) return;
      await api("DELETE", "/api/companions/" + id);
      await refresh("companions");
    }, "ghost");
  }
  function companion(box, w) {
    const message = el("span", "ps-status");
    const title = el("strong", "ps-fill", w.service?.name || "配套服务");
    const controls = row(title, message);
    const pair = button("生成配对码", async () => {
      const data = await api("POST", "/api/companions/pair", { page: w.name });
      if (!box.contains(controls)) return;
      const code = el("code", "ps-fill", data.code);
      const copy = button("复制", async () => {
        const res = await window.neos.copyText(data.code);
        if (!res.ok) throw new Error("无法复制，请手动选择配对码");
        toast("配对码已复制");
      });
      const expires = Date.now() + data.expires_in * 1000;
      box.replaceChildren(controls, row(code, copy), el("small", "dim", "在配套程序中输入此码，2 分钟内有效。"));
      pair.hidden = true;
      const watch = setInterval(() => {
        if (!code.isConnected) return clearInterval(watch);
        if (Date.now() > expires) { clearInterval(watch); pair.hidden = false; box.replaceChildren(controls); }
      }, 1000);
    }, "primary");
    const revoke = disconnect(w.companion);
    revoke.hidden = true;
    controls.append(pair, revoke);
    box.append(controls, el("small", "dim", "配对后，程序可向关联页面发送数据，读取前台页面选项并接收操作。"));
    return data => {
      const item = data.links.find(link => link.id === w.companion);
      message.textContent = item ? item.online ? "已连接" : "等待程序连接" : "未配对";
      if (item) box.replaceChildren(controls);
      pair.hidden = !!item || !!box.querySelector("code");
      revoke.hidden = !item;
    };
  }
  function mount(id, w) {
    const host = document.getElementById(id);
    if (!host) return;
    const panels = new Map();
    if (w?.native_control === "pip") panels.set("pip", pip);
    if (w?.native_control === "radio") panels.set("radio", box => radio(box, id === "screen-service"));
    if (w?.companion && !w.service?.runtime) panels.set("companions", box => companion(box, w));
    if (w?.service?.runtime || w?.dependencies?.length) panels.set("plugins", box => managedPage(box, w, id === "drawer-service"));

    const key = JSON.stringify([w?.name, w?.companion, w?.service, ...panels.keys()]);
    if (host.dataset.panels === key) return;
    host.dataset.panels = key;
    for (const [slot, item] of mounted) if (item.surface === id) mounted.delete(slot);
    host.replaceChildren();
    host.hidden = !panels.size;
    for (const [type, create] of panels) {
      const box = panels.size === 1 ? host : el("div", "page-service");
      if (box !== host) host.append(box);
      const paint = create(box);
      mounted.set(id + "/" + type, { surface: id, type, paint });
      if (states.has(type)) paint(states.get(type));
      void refresh(type);
    }
    background();
  }
  async function install(folder = "") {
    folder ||= await window.neos.pickFolder();
    if (!folder) return;
    const result = await window.neos.pluginConsent({ folder });
    if (result.canceled) return;
    if (result.installed) {
      if (S.view !== "plugins" && !result.page) showView("plugins");
      await loadWidgets();
      requests.delete("plugins");
      await refresh("plugins");
      if (S.view === "plugins") workspace.select(result.id);
    }
    if (result.error) throw new Error(result.error);
    toast("已安装 " + result.name);
    return result.page;
  }

  async function operate(id, action) {
    try {
      if (action === "authorize") {
        const result = await window.neos.pluginConsent({ id });
        if (result.error) throw new Error(result.error);
      } else {
        await api("POST", "/api/plugins/" + id + "/" + action);
      }
    } finally {
      requests.delete("plugins");
      await refresh("plugins");
    }
  }

  function runtimeControls(p) {
    const h = p.host;
    const active = h.enabled;
    const action = active ? "stop" : h.authorized ? "start" : "authorize";
    const label = active ? "停用" : !h.authorized ? "授权并启用" : h.error ? "重试" : "启用";
    const text = { idle: "按需待机", running: "运行中", starting: "启动中…", error: "启动失败", stopped: h.authorized ? "已停用" : "待授权" };
    const status = el("span", "ps-status", text[h.state]);
    status.classList.toggle("is-error", !!h.error);
    if (h.state === "running") status.prepend(el("i", "ps-live"));
    const control = button(label, () => operate(p.id, action), active ? "" : "primary");
    return [status, control];
  }

  function managedPage(box, w, drawer) {
    let last = "";
    return data => {
      const p = data.plugins.find(item => item.id === (w.plugin || w.service?.plugin));
      const deps = (p?.dependencies ?? data.contracts.flatMap(c => c.consumers))
        .filter(d => d.page === w.name && (p || !d.plugin));
      const routes = deps.map(dep => data.contracts?.find(c => c.id === dep.id));
      const key = JSON.stringify([p?.host, deps, routes.map(c => c?.providers),
        deps.map(dep => data.plugins.find(pkg => pkg.id === dep.provider)?.host)]);
      if (last === key) return;
      last = key;
      const wasOpen = box.querySelector(".page-sources")?.open;
      box.replaceChildren();
      if (p && w.service?.runtime) {
        box.append(row(el("strong", "ps-fill", w.service.name), ...runtimeControls(p)));
        if (p.host.error) box.append(el("small", "dim", p.host.error));
      }
      const displayed = new Set(p && w.service?.runtime ? [p.id] : []);
      const advanced = el("details", "ps-more page-sources");
      advanced.append(el("summary", "", "高级设置"));
      advanced.open = !!wasOpen;
      for (const [i, dep] of deps.entries()) {
        const c = routes[i];
        const needsAccess = ["unbound", "restricted"].includes(dep.state);
        if (drawer && c && !c.host_only && c.providers.length) {
          const label = el("span", "ps-fill", c.title);
          const sdk = c.providers.find(s => s.id === "builtin" && !s.plugin);
          if (sdk && c.configurable) {
            advanced.append(row(el("span", "ps-fill", c.title + "（全局）"), capabilityButton(c, sdk)));
          }
          if (c.providers.length > 1) {
            advanced.append(row(label, sourcePicker(c, dep)));
          } else if (needsAccess || dep.selected) {
            const provider = c.providers[0];
            const action = dep.selected ? "恢复默认" : "允许读取";
            label.textContent = provider.name;
            advanced.append(row(label, button(action, () =>
              changeSource(c, dep.page, dep.selected ? "" : provider.id))));
          }
          if (dep.required && needsAccess) advanced.open = true;
          if (needsAccess) continue;
        }
        if (dep.state === "offline" && displayed.has(dep.provider)) continue;
        const provider = dep.source === "builtin" ? null : data.plugins.find(pkg => pkg.id === dep.provider);
        if (dep.state !== "ready" && dep.required && provider?.host.state !== "idle") box.append(resolveDependency(dep));
        else if (provider && !displayed.has(provider.id)) {
          displayed.add(provider.id);
          box.append(row(el("strong", "ps-fill", provider.name), ...runtimeControls(provider)));
        }
      }
      if (advanced.childElementCount > 1) box.append(advanced);
      box.hidden = !box.childElementCount;
    };
  }

  function resolveDependency(dep) {
    const labels = { unbound: "选择来源", restricted: "确认读取权限", missing: "安装插件",
      offline: "管理插件", disabled: "启用插件" };
    const action = () => {
      if (dep.state === "missing") return install();
      if (dep.provider && ["disabled", "offline"].includes(dep.state)) {
        if (S.view !== "plugins") showView("plugins");
        workspace.select(dep.provider, dep.state === "offline");
      } else editPage(dep.page);
    };
    return row(el("span", "dim ps-fill", pageTitle(dep.page) + " 需要 " + dep.title),
      button(labels[dep.state], action));
  }

  function editPage(key) {
    const index = S.pages.findIndex(p => p.name === key);
    showView("screen");
    openDrawer(index >= 0 ? { mode: "edit", index } : { mode: "add", name: key });
  }

  let workspace;
  const pageTitle = key => widget(key)?.title || key;

  function section(title) {
    const block = el("section", "plugin-section");
    if (title) block.append(el("h3", "", title));
    return block;
  }

  function detailHeader(title, meta, topic) {
    const art = el("span", "plugin-art");
    art.append(pluginArtwork(topic));
    const copy = el("div", "plugin-heading");
    copy.append(el("h3", "", title), el("span", "dim", meta));
    const header = row(art, copy);
    header.classList.add("plugin-header");
    return header;
  }

  function pagePreview(key, single, caption = pageTitle(key)) {
    const index = S.pages.findIndex(p => p.name === key);
    const used = S.pages[index];
    const preview = el("button", "ps-page");
    preview.type = "button";
    preview.setAttribute("aria-label", (used ? "编辑 " + used.label : "添加页面") + " · " + caption);
    const copy = el("span", "ps-page-copy");
    copy.append(el("span", "ps-fill", caption));
    if (single) {
      const description = widget(key)?.description;
      if (description) copy.append(el("span", "dim", description));
      const action = el("span", "ps-open", used ? "编辑 " + used.label : "查看页面");
      action.append(icon("m9 6 6 6-6 6"));
      copy.append(action);
    } else {
      if (used) copy.append(el("span", "dim", used.label));
      copy.append(icon("m9 6 6 6-6 6"));
    }
    preview.append(thumb(previewUrl(used?.entry || key, used?.label, 240)), copy);
    preview.onclick = () => editPage(key);
    return preview;
  }

  function previews(keys, title) {
    const block = section(title);
    const grid = el("div", keys.length === 1 ? "ps-pages single" : "ps-pages");
    for (const key of keys) grid.append(pagePreview(key, keys.length === 1));
    block.append(grid);
    return block;
  }

  // Keep one wired copy of each form in the document, even when filtering the directory.
  function parkSettings(next) {
    const depot = $("#plugin-settings");
    const detail = $("#plugin-detail");
    if (detail.dataset.key !== next) mount("plugin-media", null);
    depot.append(...detail.querySelectorAll("[data-cap], #plugin-media"));
  }

  function showPlugin(p, data) {
    const managed = p.services.some(s => s.runtime === "python");
    const item = el("article", "ps-plugin");
    item.dataset.plugin = p.id;
    const exports = data.contracts.filter(c => c.providers.some(s => s.plugin === p.id));
    const pages = p.pages.map(page => page.file.slice(0, -5));
    const others = p.consumers.filter(key => !pages.includes(key));
    const subtitle = pages.length === 1 ? (p.bundled ? "内置插件" : "自行安装") : pages.length ? pages.length + " 张屏幕页面" :
      others.length ? "供 " + others.length + " 张页面使用" : "暂无页面使用";
    const heading = detailHeader(p.name, subtitle, primaryTopic(p, exports));
    item.append(heading);

    const settings = el("div", "plugin-options");
    for (const c of exports) {
      const source = c.providers.find(s => s.plugin === p.id && s.id === "builtin");
      if (source) {
        const form = document.querySelector('[data-cap="' + c.topic + '"]');
        if (form) settings.append(form);
        if (c.topic === "radio" || c.topic === "pip") {
          mount("plugin-media", { name: p.id, native_control: c.topic });
          settings.append($("#plugin-media"));
        }
        if (c.configurable && !form?.querySelector("[data-plugin-toggle]")) {
          heading.append(capabilityButton(c, source, exports.length > 1 ? c.title : ""));
        }
      }
      if (c.replaceable && c.providers.length > 1) {
        const label = { fallback: "优先使用", aggregate: "合并日程" }[c.strategy] || "默认来源";
        settings.append(row(el("span", "ps-fill", (exports.length > 1 ? c.title + " · " : "") + label),
          sourcePicker(c)));
      }
    }
    for (const dep of p.dependencies) {
      if (dep.state === "offline" && data.plugins.some(pkg => pkg.id === dep.provider && pkg.host.state === "idle")) continue;
      if (dep.state === "ready" || !dep.required || (dep.provider === p.id && ["disabled", "offline"].includes(dep.state))) continue;
      item.append(resolveDependency(dep));
    }
    if (pages.length) item.append(previews(pages, pages.length === 1 ? "" : "屏幕页面"));
    if (settings.childElementCount) item.append(settings);
    if (others.length) item.append(previews(others, "关联页面"));

    const group = el("details", "ps-more plugin-management");
    group.append(el("summary", "", "高级管理"), el("div", "dim", "版本 " + p.version));
    if (managed) group.append(row(el("span", "ps-fill", "后台服务"), ...runtimeControls(p)));
    if (p.host.error) group.append(el("div", "ps-error", p.host.error));
    const related = new Set(p.dependencies.map(d => d.provider));
    const grid = el("div", "plugin-connections");
    for (const pkg of data.plugins) {
      if (pkg.id === p.id || !related.has(pkg.id)) continue;
      const link = el("button", "plugin-jump");
      link.type = "button";
      link.append(el("span", "ps-fill", pkg.name), icon("m9 6 6 6-6 6"));
      link.onclick = () => workspace.select(pkg.id);
      grid.append(link);
    }
    if (grid.childElementCount) group.append(el("div", "dim", "使用的插件"), grid);
    const actions = row(button("查看文件", () => window.neos.showItem(p.folder + "/" + p.manifest)));
    if (managed && p.host.authorized) {
      if (p.host.state === "running") actions.append(button("重启", () => operate(p.id, "restart")));
      actions.append(button("撤销授权", async () => {
        if (window.confirm("停止「" + p.name + "」并撤销后台运行授权？页面将保留。")) await operate(p.id, "revoke");
      }, "ghost"));
    }
    if (!p.bundled) actions.append(button("移除插件", async () => {
      const impact = others.length ? "\n以下页面会失去此数据源：" + others.map(pageTitle).join("、") : "";
      if (!window.confirm("移除「" + p.name + "」并停止关联服务？原目录会保留。" + impact)) return;
      await api("DELETE", "/api/plugins/" + p.id);
      await loadWidgets();
      requests.delete("plugins");
      await refresh("plugins");
      await refresh("companions");
    }, "ghost danger"));
    group.append(actions);
    item.append(group);
    return item;
  }

  function capabilityButton(c, source, title = "") {
    return button((source.enabled ? "停用" : "启用") + title, async () => {
      const affected = c.consumers.filter(d => d.source === "builtin").map(d => pageTitle(d.page));
      if (source.enabled && affected.length &&
          !window.confirm("停用「" + c.title + "」会影响 " + affected.join("、") + "，继续吗？")) return;
      await api("PUT", "/api/capabilities/" + c.topic, { enabled: !source.enabled });
      requests.delete("plugins");
      await refresh("plugins");
    }, source.enabled ? "" : "primary");
  }

  async function changeSource(c, page, source) {
    const name = c.providers.find(p => p.id === source)?.name;
    if (source && page !== "builtin" &&
        !window.confirm("允许「" + pageTitle(page) + "」读取「" + name + "」的数据？")) return false;
    await api("PUT", "/api/plugins/sources", { capability: c.id, source, consumer: page });
    requests.delete("plugins");
    await refresh("plugins");
    toast("已更新来源");
    return true;
  }

  function sourcePicker(c, dep = null) {
    const page = dep?.page || "builtin";
    const selected = dep ? dep.selected : c.selected;
    const select = field("select", (dep ? pageTitle(page) : "默认") + " · " + c.title + "来源");
    const current = c.providers.find(p => p.id === dep?.source);
    const defaults = !dep ? (c.strategy === "aggregate" ? "不合并" : "系统默认") :
      selected ? "恢复默认" : current ? current.name + "（默认）" : "选择来源";
    select.append(option("", defaults));
    for (const source of c.providers) {
      if (source.id === "builtin" && !dep) continue;
      select.append(option(source.id, source.name + (source.enabled ? "" : "（已停止）")));
    }
    select.value = selected || "";
    select.onchange = async () => {
      select.disabled = true;
      try {
        if (!await changeSource(c, page, select.value)) select.value = selected;
      } catch (error) {
        select.value = selected;
        toast(errMessage(error), true);
      } finally { select.disabled = false; }
    };
    return select;
  }

  function showLinks(links) {
    const list = section("已配对服务");
    for (const link of links) {
      list.append(row(el("span", "ps-fill", link.name), el("span", "dim", link.online ? "已连接" : "离线"),
        disconnect(link.id)));
    }
    return list;
  }

  function refreshCatalog() {
    const data = states.get("plugins");
    if (data && mounted.has("plugin-list")) workspace.update(data, states.get("companions"));
  }

  function pluginsView(visible) {
    if (!visible) {
      mounted.delete("plugin-list");
      mounted.delete("companion-list");
      return;
    }
    void loadCapabilities();
    workspace ||= createPluginWorkspace({ showPlugin, parkSettings, showLinks,
      installExample: install });
    mounted.set("plugin-list", { type: "plugins", paint: refreshCatalog });
    mounted.set("companion-list", { type: "companions", paint: refreshCatalog });
    refreshCatalog();
    requests.delete("plugins");
    void refresh("plugins");
    void refresh("companions");
  }
  function event(e) {
    if (["radio","pip"].includes(e.type)) update(e.type, e);
    else if (e.type === "status") {
      requests.clear();
      for (const type of new Set(["radio", ...Array.from(mounted.values(), m => m.type)])) void refresh(type);
    } else if (e.channel === "pip") void refresh("pip");
    else if (e.type === "plugins" || e.type === "plugin-library") {
      if (e.type === "plugin-library") void loadWidgets().catch(() => {});
      requests.delete("plugins");
      void refresh("plugins");
    } else if (e.type === "capability" && mounted.has("plugin-list")) {
      void refresh("plugins");
    } else if (e.type === "companions") {
      requests.delete("companions");
      void refresh("companions");
    }
  }
  return { mount, pluginsView, refreshCatalog, event, install, pending: () => requests.size > 0 };
})();
