// A searchable directory and a single detail view. Installation origin only affects grouping.
function pluginArtwork(topic) {
  const paths = {
    clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l3 2",
    calendar: "M4 5h16v15H4zM4 10h16M8 3v4m8-4v4M8 14h2m4 0h2",
    weather: "M7 19a4 4 0 1 1 .5-8 5.5 5.5 0 0 1 10.7 1.4A3.4 3.4 0 0 1 18 19ZM4 4l1 1m5-3v2M2 9h2",
    media: "M9 17V6l11-2v11M9 9l11-2M9 17a3 3 0 1 1-6 0 3 3 0 1 1 6 0Zm11-2a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
    artwork: "M3 4h18v16H3zM3 16l5-5 5 5 3-3 5 5M16 8h.1",
    lyrics: "M4 5h9M4 10h7M4 15h4M17 16V6l4-1M17 16a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
    radio: "M3 8h18v12H3zM4 8l13-5M9 14a1 1 0 1 1-2 0 1 1 0 1 1 2 0M13 12h5m-5 4h5",
    audio: "M4 16v-5a8 8 0 0 1 16 0v5M4 13h4v7H6a2 2 0 0 1-2-2zM20 13h-4v7h2a2 2 0 0 0 2-2z",
    spectrum: "M3 10v4m4-8v12m5-15v18m5-14v10m4-7v4",
    system: "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
    pip: "M20 9V4H3v15h5m3-7h10v7H11z",
    keyboard: "M2 5h20v14H2zM6 9h.1m4 0h.1m4 0h.1m4 0h.1M8 15h8",
    agent: "M4 5h16v14H4zM8 9l3 3-3 3m6 0h3",
    timer: "M20 14a8 8 0 1 1-16 0 8 8 0 1 1 16 0ZM12 14l3-4M9 2h6m-3 0v4m6 2 2-2",
    traffic: "M3 12h4l3-8 4 16 3-8h4",
    status: "M12 14a2 2 0 1 1 0-4 2 2 0 1 1 0 4ZM7 7a7 7 0 0 0 0 10m10-10a7 7 0 0 1 0 10M4 4a11 11 0 0 0 0 16M20 4a11 11 0 0 1 0 16",
    pages: "M3 4h18v13H3zM8 21h8m-4-4v4",
    service: "M3 4h18v6H3zM3 14h18v6H3zM7 7h.5M7 17h.5",
    plugin: "M3 3h7v7H3zM14 14h7v7h-7zM3 14h7v7H3zM17.5 3v7M14 6.5h7",
  };
  const key = { keymap: "keyboard", typing: "keyboard", media_history: "media" }[topic] || topic;
  return icon(paths[key] || paths.service);
}

function canSelectSource(contract, consumer) {
  const providers = contract.providers;
  if (!consumer) return contract.replaceable && providers.length > 1;
  return !contract.host_only && providers.length > 0 &&
    (!consumer.inherits || providers.length > 1 || providers[0].id !== "builtin");
}

function createPluginWorkspace({ showPlugin, showSource, showLinks, installExample }) {
  const rail = $("#plugin-list");
  const detail = $("#plugin-detail");
  const search = $("#plugin-query");
  const tabs = $$("#plugin-tabs button");
  const selected = { plugins: "", sources: "" };
  const offsets = { plugins: 0, sources: 0 };
  const queries = { plugins: "", sources: "" };
  let mode = "plugins", data, links = [];
  let lastRender = "", lastDetail = "";

  function entryGroups() {
    const titles = keys => keys.map(key => widget(key)?.title || key);
    if (mode === "sources") {
      function sourceName(c) {
        if (c.providers.length !== 1) return c.title;
        const provider = data.plugins.find(p => p.id === c.providers[0].plugin);
        return provider && provider.name !== c.title ? c.title + " · " + provider.name : c.title;
      }
      const sources = data.contracts.map(c => ({
        id: c.id, name: sourceName(c), topic: c.topic || "service",
        keywords: [...c.providers.map(p => p.name), ...titles(c.consumers.map(d => d.page))],
        editable: !c.providers.length || canSelectSource(c) || c.consumers.some(d => canSelectSource(c, d)),
        render: () => showSource(c, data),
      }));
      return [["可配置", sources.filter(c => c.editable)], ["默认连接", sources.filter(c => !c.editable)]];
    }
    const entries = data.plugins.map(p => {
      const names = p.pages.map(page => page.file.slice(0, -5));
      const sources = data.contracts.filter(c => c.providers.some(s => s.plugin === p.id));
      return {
        id: p.id, name: p.name, bundled: p.bundled, pages: names,
        keywords: [...titles(names), ...p.services.map(s => s.name), ...sources.map(c => c.title)],
        topic: sources[0]?.topic || (p.services.length ? names.length ? "plugin" : "service" : "pages"),
        state: p.host.error ? "error" : p.host.state === "running" ? "running" : "",
        render: () => showPlugin(p, data),
      };
    });
    const groups = [
      ["自行安装", entries.filter(p => !p.bundled)],
      ["随应用安装", entries.filter(p => p.bundled)],
    ];
    if (links.length) groups.push(["外部服务", [{
      id: "/links", name: "已配对服务", topic: "service", keywords: links.map(l => l.name),
      render: () => showLinks(links),
    }]]);
    return groups;
  }

  function render(reveal = false) {
    if (!data) return;
    const query = search.value.trim().toLowerCase();
    const list = [], content = document.createDocumentFragment();
    const previousFocus = document.activeElement;
    const focusId = rail.contains(previousFocus) && previousFocus instanceof HTMLElement && previousFocus.dataset.entry;
    for (const [label, items] of entryGroups()) {
      const matches = items.filter(item => [item.name, item.id, ...item.keywords]
        .some(text => text.toLowerCase().includes(query)));
      const examples = label === "自行安装" ? (S.info?.examplePlugins || []).filter(example =>
        !data.plugins.some(p => p.id === example.id) && example.name.toLowerCase().includes(query)) : [];
      if (!matches.length && !examples.length) continue;
      const title = el("h3", "", label);
      if (matches.length) title.append(el("span", "", matches.length));
      content.append(title);
      for (const item of matches) {
        const node = el("button", "plugin-entry");
        node.type = "button";
        node.dataset.entry = item.id;
        node.title = item.name;
        node.append(pluginArtwork(item.topic), el("span", "ps-fill", item.name));
        if (item.state) {
          const dot = el("i", "ps-live " + item.state);
          dot.title = item.state === "running" ? "运行中" : "启动失败";
          node.append(dot);
        }
        node.onclick = () => {
          selected[mode] = item.id;
          display(item);
        };
        list.push(item);
        content.append(node);
      }
      for (const example of examples) {
        const add = el("button", "plugin-entry plugin-example", "安装" + example.name + "示例");
        add.prepend(icon("M12 5v14M5 12h14"));
        add.onclick = () => act(() => installExample(example.folder));
        content.append(add);
      }
    }
    function display(item) {
      for (const node of rail.querySelectorAll("[data-entry]")) {
        const chosen = node.dataset.entry === item.id;
        node.setAttribute("aria-current", chosen ? "page" : "false");
        node.tabIndex = chosen ? 0 : -1;
        if (chosen && reveal) node.scrollIntoView({ block: "nearest" });
      }
      const key = mode + "/" + item.id;
      if (lastDetail === key) return;
      const same = detail.dataset.key === key;
      const offset = same ? detail.scrollTop : 0;
      const expanded = same && detail.querySelector("details[open]");
      const focus = same && detail.contains(previousFocus) && previousFocus instanceof HTMLElement
        ? previousFocus.getAttribute("aria-label") || previousFocus.textContent : null;
      detail.replaceChildren(item.render());
      detail.dataset.key = lastDetail = key;
      if (expanded && detail.querySelector("details")) detail.querySelector("details").open = true;
      detail.scrollTop = offset;
      if (focus) [...detail.querySelectorAll("button, select, summary")].find(node =>
        (node.getAttribute("aria-label") || node.textContent) === focus)?.focus({ preventScroll: true });
    }
    const offset = rail.scrollTop;
    rail.replaceChildren(content);
    rail.scrollTop = offset;
    const current = list.find(item => item.id === selected[mode]) ||
      list.find(item => !item.bundled && item.pages?.length > 1) ||
      list.find(item => !item.bundled && item.pages?.length) ||
      list.find(item => !item.bundled) || list.find(item => item.pages?.length > 1) || list[0];
    if (current) {
      if (!query) selected[mode] = current.id;
      display(current);
      if (focusId) [...rail.querySelectorAll("[data-entry]")].find(n => n.dataset.entry === focusId)?.focus({ preventScroll: true });
    } else {
      lastDetail = "";
      detail.replaceChildren(el("p", "dim plugin-empty", query ? "没有匹配的结果" : "暂无可显示的内容"));
    }
  }

  function select(next, id = "") {
    offsets[mode] = rail.scrollTop;
    queries[mode] = search.value;
    mode = next;
    if (id) {
      selected[mode] = id;
      queries[mode] = "";
    }
    search.value = queries[mode];
    search.placeholder = mode === "plugins" ? "搜索插件或页面" : "搜索数据源或页面";
    search.setAttribute("aria-label", search.placeholder);
    for (const tab of tabs) {
      const active = tab.dataset.pluginTab === mode;
      tab.setAttribute("aria-pressed", String(active));
      tab.classList.toggle("active", active);
    }
    render(true);
    if (id) detail.focus({ preventScroll: true });
    else if (offsets[mode]) rail.scrollTop = offsets[mode];
  }

  for (const tab of tabs) tab.onclick = () => select(tab.dataset.pluginTab);
  search.oninput = () => { rail.scrollTop = 0; render(true); };
  search.onkeydown = e => {
    if (e.isComposing || !["ArrowDown", "Enter"].includes(e.key)) return;
    e.preventDefault();
    rail.querySelector('[aria-current="page"]')?.focus();
  };
  rail.onkeydown = e => {
    if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) return;
    const entries = [...rail.querySelectorAll("[data-entry]")];
    const index = entries.indexOf(e.target);
    if (index < 0) return;
    e.preventDefault();
    const next = e.key === "Home" ? 0 : e.key === "End" ? entries.length - 1 : index + (e.key === "ArrowDown" ? 1 : -1);
    if (entries[next]) {
      entries[next].focus();
      entries[next].click();
    } else if (next < 0) search.focus();
  };
  function update(catalog, connections) {
    data = catalog;
    links = connections?.links || [];
    // Status events repeat frequently. Leave open pickers, focus and previews intact on identical snapshots.
    const key = JSON.stringify([data, links, S.pages, S.widgets.map(w => [w.name, w.title, w.mtime])]);
    if (lastRender === key) return;
    const initial = !lastRender;
    lastRender = key;
    lastDetail = "";
    render(initial);
  }
  return { update, select };
}
