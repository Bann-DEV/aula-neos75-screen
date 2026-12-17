// One controller per visible surface. Page metadata can select a paired service,
// but only built-in pages get native media controls.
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
      if (requests.get(type) === key) requests.delete(type);
    }
  }
  const radioAction = async (action, params = {}) => {
    update("radio", await api("POST", "/api/radio/action", { action, params }));
  };
  function background() {
    const host = $("#radio-background");
    const state = states.get("radio");
    if (!host) return;
    const show = !!state?.playing && mounted.get("screen-service")?.type !== "radio";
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
    const mute = button("静音", () => radioAction("toggle_mute"), "ghost");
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
      play.textContent = state.playing ? "暂停" : "播放";
      mute.textContent = state.muted ? "取消静音" : "静音";
      status.textContent = state.error || (state.playing ? state.status === "playing" ? "直播中" : "连接中…" : "已暂停");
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
      mode.disabled = source.disabled = scan.disabled = armed;
      scan.hidden = armed;
      toggle.textContent = armed ? "停止投屏" : "开始投屏";
      toggle.classList.toggle("primary", !armed);
      status.classList.toggle("is-error", !!state.error);
      status.textContent = state.error || (!armed ? "仅在此页显示时采集" : !state.visible ? "切到此页后开始采集" :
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
    const type = w?.companion ? "companions" : w?.group === "neos" &&
      ["neos_pip","neos_radio"].includes(w.name) ? w.name.slice(5) : "";
    const key = w?.companion ? w.companion + "/" + w.name : type;
    if (mounted.get(id)?.key === key) return;
    mounted.delete(id);
    host.hidden = !type;
    host.replaceChildren();
    if (type) {
      const paint = type === "companions" ? companion(host, w) : type === "pip" ? pip(host) : radio(host, id === "screen-service");
      mounted.set(id, { key, type, paint });
      if (states.has(type)) paint(states.get(type));
      void refresh(type);
    }
    background();
  }
  async function install(folder = "") {
    folder ||= await window.neos.pickFolder();
    if (!folder) return;
    const spec = await api("POST", "/api/plugins/inspect", { folder });
    const services = spec.services.map(s => s.entry ? s.name + " (" + s.entry + ")" : s.name).join("、");
    const details = [spec.pages.length + " 张页面", services && "配套服务 · " + services].filter(Boolean).join("\n");
    if (!window.confirm("安装「" + spec.name + "」 " + spec.version + "？\n\n" + details +
        "\n\n预览会运行页面脚本，请确认来源可信。配套程序需自行启动并配对。")) return;
    await api("POST", "/api/plugins/install", { folder, digest: spec.digest });
    await loadWidgets();
    settings();
    toast("已安装 " + spec.name);
    return spec.pages[0].file.slice(0, -5);
  }

  function settings() {
    const plugins = $("#plugin-list");
    if (plugins) {
      const paint = data => {
        plugins.replaceChildren(...data.plugins.map(p => {
          const group = el("details", "ps-more");
          group.open = data.plugins.length === 1;
          group.append(el("summary", "", p.name + " · " + p.version + " · " + p.pages.length + " 张页面"));
          for (const page of p.pages) {
            const name = page.file.slice(0, -5);
            const w = widget(name);
            group.append(row(el("span", "ps-fill", w?.title || name),
              button("页面详情", () => {
                showView("screen");
                openDrawer({ mode: "add", name });
              })));
          }
          for (const svc of p.services) {
            const info = el("div", "dim", svc.name + (svc.entry ? " · 手动运行 " + svc.entry : " · 使用外部程序"));
            if (svc.entry) info.title = "通过「查看文件」找到配套程序，启动后在页面详情中配对";
            group.append(info);
          }
          const reveal = button("查看文件", () =>
            window.neos.showItem(S.info.dataDir + "/plugins/" + p.id + "/neos75.json"));
          group.append(row(reveal, button("移除插件", async () => {
            if (!window.confirm("移除「" + p.name + "」的页面和配对？原目录会保留。")) return;
            await api("DELETE", "/api/plugins/" + p.id);
            await loadWidgets();
            await refresh("plugins");
            await refresh("companions");
          }, "ghost danger")));
          return group;
        }));
        if (!data.plugins.length) {
          plugins.append(el("p", "", "从文件夹安装一组页面。配套程序由你启动，配对后才会同步数据。"));
        }
        if (S.info?.examplePlugin && !data.plugins.some(p => p.id === "storage")) {
          plugins.append(button("安装磁盘空间示例", () => install(S.info.examplePlugin)));
        }
      };
      mounted.set("plugin-list", { type: "plugins", paint });
      void refresh("plugins");
    }
    const list = $("#companion-list");
    if (!list) return;
    const paint = data => {
      list.replaceChildren(...data.links.map(item => row(el("span", "ps-fill", item.name),
        el("span", "dim", item.online ? "已连接" : "离线"), disconnect(item.id))));
      if (!data.links.length) list.textContent = "在页面详情中生成配对码，交给你信任的程序。";
    };
    mounted.set("companion-list", { type: "companions", paint });
    void refresh("companions");
  }
  function event(e) {
    if (["radio","pip"].includes(e.type)) update(e.type, e);
    else if (e.type === "status") {
      requests.clear();
      for (const type of new Set(["radio", ...Array.from(mounted.values(), m => m.type)])) void refresh(type);
    } else if (e.channel === "pip") void refresh("pip");
    else if (e.type === "companions") {
      requests.delete("companions");
      void refresh("companions");
    }
  }
  return { mount, settings, event, install };
})();
