"use strict";

// Both destinations use the library, including configured variants already in the cycle.
function addPageChoices(select, prefix, selected) {
  const seen = new Set([...select.options].map(o => o.value));
  const presets = new Set([...select.options].map(o => o.dataset.page).filter(Boolean));
  function group(label, items) {
    const list = el("optgroup");
    list.label = label;
    for (const [key, title] of items) {
      const value = prefix + key;
      if (seen.has(value)) continue;
      seen.add(value);
      list.append(new Option(title, value));
    }
    if (list.children.length) select.append(list);
  }
  group("当前配置", S.pages.filter(p => p.entry.includes("?")).map(p => [p.entry, p.title + " · " + p.label]));
  group("页面库", S.widgets.filter(w => !presets.has(w.name))
    .map(w => [w.name, w.title]));
  if (selected && !seen.has(selected)) group("不可用", [[selected.slice(prefix.length), "页面已移除"]]);
  select.value = selected;
}

const screenRules = (() => {
  const labels = { idle:"空闲秒数", locked:"已锁定", display_off:"显示器熄灭", event:"新通知", playing:"正在播放", app:"应用", title:"标题", artist:"歌手", state:"任务状态",
    project:"项目", items:"日程", phase:"计时阶段", focusing:"专注状态", gpu:"GPU 占用率", cpu:"CPU 占用率",
    mem:"内存占用率", temp:"温度", muted:"静音", volume:"音量", mode:"状态", up:"上传速度", down:"下载速度" };
  const actions = {page:"临时显示", saver:"显示屏保", banner:"顶部提醒", off:"关闭背光", hold:"保持亮屏", status:"同步状态"};
  const modes = {meeting:"会议中", focus:"专注中", away:"暂离", onair:"直播中"};
  const operators = {event:"收到事件", eq:"等于", in:"任一匹配", gte:"不低于", lte:"不高于", soon:"分钟内开始"};
  const choices = {
    "agent.progress@1/state":{"waiting,error":"等待确认或出错", waiting:"等待确认", error:"出错", running:"运行中", done:"已完成"},
    "media.now-playing@1/playing":{true:"播放中", false:"暂停"},
    "radio.playback@1/playing":{true:"播放中", false:"暂停"},
    "audio.endpoint@1/muted":{true:"已静音", false:"未静音"},
    "focus.timer@1/focusing":{true:"正在专注", false:"未在专注"},
    "focus.timer@1/phase":{work:"专注", break:"短休", long:"长休"},
    "desktop.session@1/display_off":{true:"已熄灭", false:"已点亮"},
    "desktop.session@1/locked":{true:"已锁定"},
  };
  let draft, sources, generation = 0;
  const isPage = effect => effect === "page" || effect === "saver";

  function selector(label, values, selected, set) {
    const input = el("select", "field");
    input.setAttribute("aria-label", label);
    for (const [value, text] of Object.entries(values)) input.add(new Option(String(text), value));
    input.value = selected;
    input.onchange = () => set(input.value);
    return input;
  }
  function button(label, fn, style = "pill ghost") {
    const b = el("button", style, label);
    b.type = "button";
    b.onclick = fn;
    return b;
  }
  function sourceId(rule) { return rule.contract + "/" + rule.source; }
  function describe(rule) {
    const source = sources[sourceId(rule)];
    const values = choices[rule.contract + "/" + rule.field];
    const condition = values?.[rule.value] || (rule.op === "event" ? (rule.value === "*" ? "每次" : rule.value) :
      rule.op === "soon" ? rule.value + " 分钟内开始" : (labels[rule.field] || rule.field) + operators[rule.op] + rule.value);
    const when = source ? source.name + " · " + condition : "数据源已移除";
    const target = isPage(rule.effect) ? widget(splitEntry(rule.target).name)?.title || "页面已移除" :
      rule.effect === "status" ? modes[rule.target] : rule.target === "{text}" ? "通知内容" : rule.target;
    return [when, actions[rule.effect] + (target ? " · " + target : "")];
  }
  function editor(rule, index) {
    const box = el("div", "rule-editor");
    const source = sources[sourceId(rule)];
    const update = changes => { Object.assign(rule, changes); draw(index); };
    const row = (title, ...fields) => {
      const line = el("div", "rule-row");
      line.append(el("span", "dim", title), ...fields);
      box.append(line);
    };
    const names = Object.fromEntries(Object.entries(sources).map(([k,v]) => [k, v.name]));
    if (!source) names[sourceId(rule)] = "数据源已移除";
    const fields = Object.fromEntries((source?.fields || [rule.field]).map(k => [k,labels[k] || k]));
    row("当", selector("数据源", names, sourceId(rule), id => update(condition(sources[id]))),
      selector("信号", fields, rule.field, field => update(condition(source, field))));
    function input(key, title, numeric = false) {
      const field = el("input", "field");
      field.type = numeric ? "number" : "text";
      field.required = true;
      field.value = rule[key];
      field.setAttribute("aria-label", title);
      if (numeric) {
        field.min = key === "duration" ? "1" : "0";
        field.max = key === "duration" ? "60" : "600";
      } else field.maxLength = key === "target" ? 100 : 256;
      field.oninput = () => {
        rule[key] = numeric ? +field.value : field.value;
        const summary = box.parentElement.querySelector(".rule-result");
        summary.textContent = describe(rule)[1];
      };
      return field;
    }
    const choicesForField = choices[rule.contract + "/" + rule.field];
    const notification = rule.source === "builtin" && rule.contract === "desktop.notification@1";
    if (choicesForField) {
      row("条件", selector("条件", choicesForField, rule.value, value => update({value, op:value.includes(",") ? "in" : "eq"})));
    } else if (notification) {
      const value = input("value", "通知来源");
      row("来源", selector("通知筛选", {any:"所有来源", filter:"指定来源"}, rule.value === "*" ? "any" : "filter",
        kind => update({value:kind === "any" ? "*" : ""})), ...(rule.value === "*" ? [] : [value]));
    } else {
      const value = input("value", "比较值");
      value.placeholder = rule.op === "in" ? "用英文逗号分隔" : "比较值";
      const ops = rule.contract === "calendar.events@1" && rule.field === "items" ? {soon: operators.soon} :
        Object.fromEntries(Object.entries(operators).filter(([k]) => k !== "soon" && (k !== "event" || rule.source !== "builtin")));
      row("条件", selector("条件", ops, rule.op, op => update({op, value:op === "event" ? "*" : rule.value})),
        ...(rule.op === "event" ? [] : [value]));
    }
    const allowed = rule.source === "builtin" && rule.contract === "desktop.session@1" && rule.field === "locked" ? {off:actions.off} : actions;
    const effect = selector("联动动作", allowed, rule.effect, effect =>
      update({effect, target: isPage(effect) ? S.widgets[0]?.name : effect === "status" ? "focus" :
        effect === "banner" && rule.op === "event" ? "{text}" : ""}));
    const targets = [];
    if (isPage(rule.effect)) {
      const pages = selector("临时显示页面", {}, rule.target, target => update({target}));
      addPageChoices(pages, "", rule.target);
      targets.push(pages);
    } else if (rule.effect === "banner" && rule.op === "event") {
      targets.push(selector("提醒内容", {original:"显示通知原文", custom:"自定义提醒"},
        rule.target === "{text}" ? "original" : "custom", kind => update({target:kind === "original" ? "{text}" : "收到新通知"})));
    } else if (rule.effect === "banner") targets.push(input("target", "提醒内容"));
    else if (rule.effect === "status") targets.push(selector("状态", modes, rule.target, target => update({target})));
    row("就", effect, ...targets);
    if (rule.effect === "banner" && rule.op === "event" && rule.target !== "{text}") {
      row("内容", input("target", "提醒文字"));
    }
    const timing = el("details", "rule-timing");
    timing.append(el("summary", "", "时间与优先级"));
    for (const [key, title] of [["enter","持续满足"], ["exit","退出延迟"], ["duration","提醒时长"]]) {
      if (rule.op === "event" ? key !== "duration" : key === "duration" && rule.effect !== "banner") continue;
      const label = el("label", "", key === "duration" ? "生效时长" : title);
      label.append(input(key, title, true), el("span", "dim", "秒"));
      timing.append(label);
    }
    if (index) timing.append(button("移到最前", () => {
      draft.rules.splice(index, 1); draft.rules.unshift(rule); draw(0);
    }));
    box.append(timing);
    const buttons = el("div", "rule-buttons");
    buttons.append(button("删除规则", () => { draft.rules.splice(index, 1); draw(); }, "pill ghost danger"),
      button("收起", () => draw(), "pill"));
    box.append(buttons);
    return box;
  }

  function condition(source, field = source.fields[0]) {
    const base = {source:source.id, contract:source.contract, field};
    if (source.id === "builtin" && source.contract === "desktop.notification@1") return {...base, op:"event", value:"*", effect:"banner", target:"{text}"};
    if (source.id === "builtin" && source.contract === "desktop.session@1") {
      return field === "idle" ? {...base, op:"gte", value:"300", effect:"saver", target:S.widgets[0]?.name} :
        {...base, op:"eq", value:"true", effect:"off", target:"", enter:0, exit:0};
    }
    if (source.contract === "calendar.events@1" && field === "items") return {...base, op:"soon", value:"10"};
    const value = Object.keys(choices[source.contract + "/" + field] || {})[0] || (field === "gpu" ? "75" : "");
    return {...base, value, op:value.includes(",") ? "in" : field === "gpu" ? "gte" : "eq"};
  }

  function draw(edit = -1) {
    const list = $("#rules-list");
    list.replaceChildren();
    $("#rules-enabled").checked = draft.enabled;
    $("#rule-count").textContent = draft.rules.length > 1 ? "从上到下优先" : "";
    $("#rule-add").disabled = draft.rules.length >= 32 || !Object.keys(sources).length;
    draft.rules.forEach((rule, index) => {
      const group = el("div", "rule-group");
      const head = el("div", "rule-head");
      const [when, result] = describe(rule);
      const label = button("", () => draw(index === edit ? -1 : index), "rule-summary");
      label.setAttribute("aria-expanded", String(index === edit));
      label.append(el("span", "ps-fill", when), el("span", "ps-fill rule-result dim", result));
      const toggle = el("label", "switch");
      const input = el("input");
      input.type = "checkbox";
      input.checked = rule.enabled;
      input.setAttribute("aria-label", when);
      input.onchange = () => { rule.enabled = input.checked; };
      toggle.append(input, el("i"));
      head.append(label, toggle);
      group.append(head);
      if (index === edit) group.append(editor(rule, index));
      list.append(group);
    });
    if (!draft.rules.length) {
      const presets = el("div", "rule-presets");
      presets.append(el("h3", "", "从常用场景开始"));
      for (const [contract, field, text, title] of [
        ["agent.progress@1","state","任务需要处理","任务等待确认或出错"],
        ["desktop.notification@1","event","{text}","收到应用通知"],
        ["calendar.events@1","items","即将开始日程","日程开始前 10 分钟"],
        ["media.now-playing@1","playing","","开始播放音乐"],
        ["system.stats@1","gpu","","GPU 占用持续达到 75%"],
      ]) {
        const source = sources[contract + "/builtin"];
        const page = S.widgets.find(w => w.dependencies?.some(d => d.id === contract && d.required));
        if (!source || (!text && !page) || !source.fields.includes(field)) continue;
        const suggestion = button("", () => add({...condition(source, field), effect:text ? "banner" : "page",
          target:text || page.name, enter:text ? 0 : field === "gpu" ? 10 : 2}), "plugin-jump");
        suggestion.append(el("span", "ps-fill", title), el("span", "dim", text ? "顶部提醒" : page.title), icon("m9 6 6 6-6 6"));
        presets.append(suggestion);
      }
      const focus = sources["focus.timer@1/builtin"];
      if (focus?.fields.includes("focusing")) {
        const sync = button("", () => add({...condition(focus, "focusing"), effect:"status", target:"focus",
          enter:0, exit:0}), "plugin-jump");
        sync.append(el("span", "ps-fill", "开始专注计时"), el("span", "dim", "同步状态"), icon("m9 6 6 6-6 6"));
        presets.append(sync);
      }
      list.append(presets);
    }
    $("#rules-note").textContent = draft.rules.length ? "转动旋钮可恢复原页。锁定时隐藏个人内容。" : "选择插件提供的信号，让小屏自动响应。";
  }

  function add(values) {
    draft.rules.push({enabled:true, enter:2, exit:5, duration:5, effect:"page", target:S.widgets[0]?.name, ...values});
    if (draft.rules.length === 1) draft.enabled = true;
    draw(draft.rules.length - 1);
  }

  async function open(standby) {
    const current = ++generation;
    draft ||= structuredClone(S.status.settings.automation);
    $("#rule-add").disabled = $("#standby-save").disabled = true;
    try {
      const {contracts, inputs} = await api("GET", "/api/plugins");
      if (current !== generation) return;
      sources = {};
      for (const [contract, spec] of Object.entries(inputs || {})) {
        sources[contract + "/builtin"] = {...spec, contract, id:"builtin"};
      }
      for (const c of contracts) for (const p of c.providers) {
        if (!p.signals?.length) continue;
        sources[c.id + "/" + p.id] = {contract:c.id, id:p.id, fields:p.signals,
          name:p.name + (p.enabled ? "" : "（已停止）")};
      }
      const cooldown = $("#rules-cooldown");
      cooldown.replaceChildren();
      for (const seconds of [...new Set([0,15,30,60,120,300,draft.cooldown])].sort((a,b) => a-b)) {
        cooldown.add(new Option(seconds ? seconds + " 秒" : "不暂停", String(seconds)));
      }
      cooldown.value = draft.cooldown;
      cooldown.onchange = () => { draft.cooldown = +cooldown.value; };
      $("#rules-enabled").onchange = e => { draft.enabled = e.target.checked; };
      $("#rule-add").onclick = () => {
        $("#standby-panel").open = false;
        add(condition(Object.values(sources)[0]));
      };
      $("#rules-form").onsubmit = async e => {
        e.preventDefault();
        const settings = await act(() => api("PUT", "/api/settings", {automation:draft, standby}), "已保存智能联动");
        if (settings) S.status.settings = settings;
      };
      draw();
    } catch (error) { toast(errMessage(error), true); }
    finally { if (current === generation) $("#standby-save").disabled = false; }
  }
  return { open, enable() { if (draft) draft.enabled = $("#rules-enabled").checked = true; }, close() { generation++; draft = undefined; } };
})();
