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
  const labels = { inactive:"锁定或显示器熄灭", idle:"无操作", idle_quiet:"无操作", locked:"已锁定", display_off:"显示器熄灭", event:"新通知", playing:"正在播放", app:"应用", title:"标题", artist:"歌手", state:"任务状态",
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
    "desktop.session@1/inactive":{true:"锁定或显示器熄灭"},
  };
  let draft, sources, generation = 0;
  const isPage = action => action === "page" || action === "saver";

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
  function symbol(action) {
    const paths = {
      page:"M3 4h18v13H3zM8 21h8M12 17v4",
      saver:"M3 4h18v16H3zM3 17l6-7 5 5 3-3 4 5M16 8h.1",
      off:"M12 3v9M6 6a9 9 0 1 0 12 0",
      banner:"M5 17h14l-1-4V9a6 6 0 0 0-12 0v4zM10 20h4",
      hold:"M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2M17 12a5 5 0 1 0-10 0 5 5 0 1 0 10 0",
      status:"M12 12a4 4 0 1 0 0-8 4 4 0 1 0 0 8M4 21a8 6 0 0 1 16 0",
      wait:"M12 7v5l3 2M21 12a9 9 0 1 0-18 0 9 9 0 1 0 18 0",
    };
    const badge = el("span", "step-icon " + action);
    badge.append(icon(paths[action]));
    return badge;
  }

  function saverOptions(step, row) {
    const {name, options} = splitEntry(step.target);
    const scene = name === "neos_aquarium" ? "aquarium" : name === "neos_rain" ? "rain" : "";
    const controls = el("div", "saver-controls");
    const update = changes => {
      step.target = joinEntry(name, {...options, ...changes});
      Object.assign(options, changes);
      if (preview.open) showPreview();
      updatePin();
    };
    if (scene === "aquarium") {
      controls.append(selector("水族箱配色", {coral:"珊瑚暖海", blue:"深海幽蓝", jade:"终端翠绿", amber:"琥珀复古"},
        options.water || "coral", water => update({water})),
        selector("时钟", {1:"显示时钟", 0:"隐藏时钟"}, options.clock ?? "1", clock => update({clock})));
    } else if (scene === "rain") {
      controls.append(selector("字符配色", {green:"荧光绿", ice:"冰蓝", amber:"琥珀橙"},
        options.ink || "green", ink => update({ink})));
    }
    const preview = el("details", "saver-preview");
    preview.append(el("summary", "", "预览屏保"));
    const pin = button("加入旋钮循环", async () => {
      pin.disabled = true;
      const result = await setPagesFrom(api("POST", "/api/pages/add", {entry:step.target}), "已加入旋钮循环");
      pin.textContent = result ? "已加入循环" : "添加失败，请重试";
      pin.disabled = !!result;
    }, "pill");
    function updatePin() {
      const added = S.pages.some(p => p.entry === step.target);
      pin.disabled = added || S.pages.length >= 8;
      pin.textContent = added ? "已加入循环" : pin.disabled ? "循环已满" : "加入旋钮循环";
    }
    updatePin();
    const box = el("div", "mirror");
    preview.append(box, pin);
    preview.ontoggle = showPreview;
    function showPreview() {
      box.replaceChildren();
      if (!preview.open) return;
      if (!scene) {
        const img = el("img");
        img.src = previewUrl(step.target, "Page 7");
        img.alt = "屏保预览";
        box.append(img);
        return;
      }
      const canvas = el("canvas");
      canvas.width = 480;
      canvas.height = 360;
      box.append(canvas);
      const draw = createScreenScene(canvas, scene, options.water || options.ink ||
        (scene === "rain" ? "green" : "coral"), options.clock !== "0");
      function tick() {
        if (!canvas.isConnected || !$("#scene-panel").open || !preview.open || document.hidden) return;
        draw.advance(.1);
        if (!matchMedia("(prefers-reduced-motion: reduce)").matches) setTimeout(tick, 100);
      }
      tick();
    }
    controls.append(preview);
    if (!scene) controls.append(el("span", "dim", "锁定时自动息屏"));
    row.append(controls);
  }

  const durationText = value => +value % 60 === 0 ? (+value / 60) + " 分钟" : value + " 秒";
  const locked = rule => rule.source === "builtin" && rule.contract === "desktop.session@1" && rule.field === "locked";
  const actionLabels = {...actions, wait:"等待"};
  function describe(item) {
    const rule = item.trigger;
    const source = sources[sourceId(rule)];
    const values = choices[rule.contract + "/" + rule.field];
    const condition = rule.contract === "desktop.session@1" && rule.field.startsWith("idle") ? "无操作 " + durationText(rule.value) : values?.[rule.value] || (rule.op === "event" ? (rule.value === "*" ? "每次" : rule.value) :
      rule.op === "soon" ? rule.value + " 分钟内开始" : (labels[rule.field] || rule.field) + operators[rule.op] + rule.value);
    const when = source ? source.name + " · " + condition : "数据源已移除";
    const result = item.steps.map(({action, target, seconds}) => {
      if (action === "wait") return "等待 " + durationText(seconds);
      const text = isPage(action) ? widget(splitEntry(target).name)?.title || "页面已移除" :
        action === "status" ? modes[target] : target === "{text}" ? "通知内容" : target;
      return actions[action] + (text ? " · " + text : "");
    }).join(" → ");
    return [item.name || when, item.name ? when + " → " + result : result];
  }

  function grip(label, index, move) {
    const handle = button("", null, "sort-handle");
    handle.append(el("span", "grip"));
    handle.title = label + "，可拖动或按上下方向键排序";
    handle.setAttribute("aria-label", handle.title);
    handle.onkeydown = e => {
      if (!["ArrowUp", "ArrowDown"].includes(e.key)) return;
      e.preventDefault();
      move(index, index + (e.key === "ArrowUp" ? -1 : 1));
    };
    return handle;
  }
  function sortable(host, move) {
    return Sortable.create(host, {
      handle:".sort-handle", animation:matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 140,
      onEnd:({oldIndex, newIndex}) => { if (oldIndex !== newIndex) move(oldIndex, newIndex); },
    });
  }
  function input(obj, key, title, min = null, max = 600) {
    const field = el("input", "field");
    field.type = min === null ? "text" : "number";
    field.required = true;
    field.value = obj[key] ?? "";
    field.setAttribute("aria-label", title);
    if (min !== null) {
      field.min = String(min);
      field.max = String(max);
    } else field.maxLength = key === "target" ? 100 : 256;
    field.oninput = () => { obj[key] = min === null ? field.value : field.valueAsNumber; };
    return field;
  }

  function interval(obj, key, title, max, minutes = false) {
    const box = el("span", "step-interval");
    const number = input(obj, key, title, 1, max);
    const unit = selector(title + "单位", {1:"秒", 60:"分钟"}, minutes ? "60" : "1", () => {
      number.max = String(max / +unit.value);
      number.dispatchEvent(new Event("input"));
    });
    number.value = String(+obj[key] / +unit.value);
    number.max = String(max / +unit.value);
    number.oninput = () => {
      const value = number.valueAsNumber * +unit.value;
      obj[key] = key === "value" ? String(value) : value;
    };
    box.append(number, unit);
    return box;
  }

  function editor(original, index = -1) {
    const dialog = $("#scene-panel");
    const item = structuredClone(original);
    const rule = item.trigger;
    const steps = $("#scene-steps");
    const name = $("#scene-name");
    name.value = item.name || "";
    $("#scene-title").textContent = index < 0 ? "新建指令" : "编辑指令";
    $("#scene-remove").hidden = index < 0 || !!item.builtin;
    $("#scene-copy").hidden = index < 0 || draft.shortcuts.length >= 33;
    $("#scene-copy").onclick = () => {
      const copy = {...item, enabled:true, name:((name.value.trim() || "指令").slice(0, 43) + " 副本")};
      delete copy.builtin;
      dialog.addEventListener("close", () => editor(copy), {once:true});
      dialog.close();
    };
    $("#scene-save").textContent = index < 0 ? "添加指令" : "保存";
    $("#scene-panel .scene-error").textContent = "";
    $(".rule-timing").open = false;
    const move = (from, to) => {
      if (to < 0 || to >= item.steps.length) return;
      item.steps.splice(to, 0, item.steps.splice(from, 1)[0]);
      renderSteps();
      steps.children[to].querySelector(".sort-handle").focus();
    };
    const sorting = sortable(steps, move);
    dialog.addEventListener("close", () => sorting.destroy(), {once:true});
    $("#scene-close").onclick = () => dialog.close();

    function trigger() {
      const host = $("#scene-trigger");
      host.replaceChildren();
      const source = sources[sourceId(rule)];
      const update = changes => {
        Object.assign(rule, changes);
        trigger();
        renderSteps();
      };
      function choose(next) {
        if (locked(next) && item.steps.some(s => !["off", "wait", "saver"].includes(s.action))) {
          if (!window.confirm("锁定时仅可显示屏保或息屏。将现有操作替换为息屏？")) return trigger();
          item.steps = [{action:"off"}];
        }
        if (next.op !== "event") for (const step of item.steps) {
          if (step.action !== "banner" && step.action !== "wait") delete step.seconds;
          if (step.action === "banner" && step.target === "{text}") step.target = "";
        }
        update(next);
      }
      const names = Object.fromEntries(Object.entries(sources).map(([k,v]) => [k, v.name]));
      if (!source) names[sourceId(rule)] = "数据源已移除";
      const fields = Object.fromEntries((source?.fields || [rule.field]).filter(k => k !== "idle_quiet" || rule.contract !== "desktop.session@1").map(k => [k,labels[k] || k]));
      host.append(selector("数据源", names, sourceId(rule), id => choose(condition(sources[id]))),
        selector("信号", fields, rule.field === "idle_quiet" ? "idle" : rule.field, field => choose(condition(source, field))));
      const values = choices[rule.contract + "/" + rule.field];
      if (rule.contract === "desktop.session@1" && ["idle","idle_quiet"].includes(rule.field)) {
        const idle = interval(rule, "value", "空闲时间", 86400, +rule.value % 60 === 0);
        const delay = el("label", "idle-delay", "持续");
        delay.append(idle, el("span", "", "后"));
        const media = el("label", "standby-row", "播放媒体时暂缓");
        const toggle = el("span", "switch");
        const flag = el("input");
        flag.type = "checkbox";
        flag.checked = rule.field === "idle_quiet";
        flag.onchange = () => { rule.field = flag.checked ? "idle_quiet" : "idle"; };
        toggle.append(flag, el("i"));
        media.append(toggle);
        host.append(delay, media);
      } else if (values && Object.keys(values).length === 1 && values[rule.value]) {
        return;
      } else if (values) {
        host.append(selector("条件", values, rule.value, value => update({value, op:value.includes(",") ? "in" : "eq"})));
      } else if (rule.source === "builtin" && rule.contract === "desktop.notification@1") {
        host.append(selector("通知筛选", {any:"所有来源", filter:"指定来源"}, rule.value === "*" ? "any" : "filter",
          kind => update({value:kind === "any" ? "*" : ""})));
        if (rule.value !== "*") {
          const value = input(rule, "value", "通知来源");
          value.placeholder = "来源名称";
          host.append(value);
        }
      } else {
        const ops = rule.contract === "calendar.events@1" && rule.field === "items" ? {soon: operators.soon} :
          Object.fromEntries(Object.entries(operators).filter(([k]) => k !== "soon" && (k !== "event" || rule.source !== "builtin")));
        host.append(selector("条件", ops, rule.op, op => update({op, value:op === "event" ? "*" : rule.value === "*" ? "" : rule.value})));
        if (rule.op !== "event") {
          const value = input(rule, "value", "比较值");
          value.placeholder = rule.op === "in" ? "用英文逗号分隔" : "比较值";
          host.append(value);
        }
      }
    }

    function newStep(action) {
      if (action === "wait") return {action, seconds:5};
      if (action === "saver") return {action, target:"neos_aquarium"};
      if (isPage(action)) return {action, target:S.widgets[0]?.name || ""};
      if (action === "status") return {action, target:"focus"};
      if (action === "banner") return {action, target:rule.op === "event" ? "{text}" : ""};
      return {action};
    }
    function renderSteps() {
      steps.replaceChildren();
      const allowed = locked(rule) ? {saver:actions.saver, off:actions.off, wait:"等待"} : actionLabels;
      item.steps.forEach((step, i) => {
        const row = el("div", "scene-step");
        const change = next => {
          item.steps[i] = next;
          renderSteps();
        };
        const type = selector("操作 " + (i + 1), allowed,
          step.action, action => change(newStep(action)));

        const args = el("div", "step-args");
        if (isPage(step.action)) {
          const pages = selector("显示页面", {}, step.target, target => { step.target = target; renderSteps(); });
          const entry = splitEntry(step.target);
          addPageChoices(pages, "", S.pages.some(p => p.entry === step.target) ? step.target : entry.name);
          pages.required = true;
          args.append(pages);
        } else if (step.action === "off") {
          const preview = el("details", "saver-preview");
          preview.append(el("summary", "", "预览息屏"), el("div", "mirror"));
          args.append(preview);
        } else if (step.action === "status") {
          args.append(selector("状态", modes, step.target, target => { step.target = target; }));
        } else if (step.action === "wait") {
          args.append(interval(step, "seconds", "等待时间", 3600, step.seconds % 60 === 0));
        } else if (step.action === "banner") {
          if (rule.op === "event") {
            args.append(selector("提醒内容", {original:"显示通知原文", custom:"自定义提醒"},
              step.target === "{text}" ? "original" : "custom", kind =>
                change({action:"banner", target:kind === "original" ? "{text}" : ""})));
          }
          if (rule.op !== "event" || step.target !== "{text}") {
            const text = input(step, "target", "提醒文字");
            text.placeholder = "输入提醒内容";
            args.append(text);
          }
        }
        const remove = button("×", () => {
          item.steps.splice(i, 1);
          renderSteps();
        }, "pill ghost round");
        remove.title = "移除第 " + (i + 1) + " 步";
        remove.setAttribute("aria-label", remove.title);
        const handle = grip("第 " + (i + 1) + " 步", i, move);
        handle.disabled = item.steps.length === 1;
        row.append(handle, symbol(step.action), type, args, remove);
        if (step.action === "saver") saverOptions(step, row);
        steps.append(row);
      });
      $("#scene-save").disabled = !item.steps.length;
      const add = $("#scene-add");
      add.replaceChildren();
      if (item.steps.length < 16) {
        const pick = selector("添加操作", {"":"＋ 添加操作", ...allowed}, "", action => {
          if (!action) return;
          item.steps.push(newStep(action));
          renderSteps();
          (steps.lastElementChild.querySelector(".step-args .field") || steps.lastElementChild.querySelector(".field")).focus();
        });
        pick.options[0].disabled = true;
        add.append(pick);
      }
      const timing = $("#scene-time");
      timing.replaceChildren();
      function seconds(obj, key, title, min, max) {
        const label = el("label", "", title);
        label.append(input(obj, key, title, min, max), el("span", "dim", "秒"));
        timing.append(label);
      }
      if (rule.op !== "event") {
        seconds(rule, "enter", "持续满足", 0, 600);
        seconds(rule, "exit", "退出延迟", 0, 600);
      }
      item.steps.forEach((s, i) => {
        if (s.action !== "wait" && (rule.op === "event" || s.action === "banner")) {
          s.seconds ??= 5;
          seconds(s, "seconds", (i + 1) + " · " + actions[s.action] + "时长", 1, 60);
        } else if (s.action !== "wait") delete s.seconds;
      });
    }
    trigger();
    renderSteps();
    $("#scene-form").onsubmit = async e => {
      e.preventDefault();
      item.name = name.value.trim();
      const shortcuts = draft.shortcuts.slice();
      const position = index < 0 ? shortcuts.length : index;
      shortcuts[position] = item;
      const enabled = draft.enabled || (index < 0 && !draft.shortcuts.some(r => r.enabled));
      if (await save({automation:{shortcuts, enabled}}, dialog)) {
        dialog.close();
        $("#rules-list").children[position].querySelector(".slot-edit").focus();
      }
    };
    $("#scene-remove").onclick = async () => {
      if (!window.confirm("删除这条指令？")) return;
      const shortcuts = draft.shortcuts.filter((_, i) => i !== index);
      if (await save({automation:{shortcuts}}, dialog)) {
        dialog.close();
        $("#rule-add").focus();
      }
    };
    dialog.showModal();
    dialog.scrollTop = 0;
  }

  function condition(source, field = source.fields[0]) {
    const base = {source:source.id, contract:source.contract, field};
    if (source.id === "builtin" && source.contract === "desktop.notification@1") return {...base, op:"event", value:"*"};
    if (source.id === "builtin" && source.contract === "desktop.session@1") {
      return {...base, enter:0, exit:0, ...(field === "idle" ? {op:"gte", value:"300"} : {op:"eq", value:"true"})};
    }
    if (source.contract === "calendar.events@1" && field === "items") return {...base, op:"soon", value:"10"};
    const value = Object.keys(choices[source.contract + "/" + field] || {})[0] || (field === "gpu" ? "75" : "");
    return {...base, value, op:value.includes(",") ? "in" : field === "gpu" ? "gte" : "eq"};
  }

  let listSorting;
  async function save(changes, dialog = null) {
    const panel = $("#rules-panel");
    const session = generation;
    panel.inert = $("#rule-add").disabled = true;
    if (dialog) {
      dialog.inert = true;
      dialog.closedBy = "none";
      dialog.querySelector(".scene-error").textContent = "";
    }
    try {
      const settings = await api("PUT", "/api/settings", changes);
      S.status.settings = settings;
      if (session !== generation) return false;
      draft = settings.automation;
      draw();
      standbyPanel.updateStatus();
      return true;
    } catch (error) {
      if (dialog) dialog.querySelector(".scene-error").textContent = errMessage(error);
      else {
        toast(errMessage(error), true);
        if (session === generation) draw();
      }
      return false;
    } finally {
      panel.inert = false;
      if (dialog) {
        dialog.inert = false;
        dialog.closedBy = "any";
      }
      if (session === generation) $("#rule-add").disabled = draft.shortcuts.length >= 33 || !Object.keys(sources).length;
    }
  }

  function add(values) {
    const {name, steps, action, target, ...trigger} = values;
    editor({enabled:true, name:name || "", trigger:{enter:2, exit:5, ...trigger},
      steps:steps || [{action:action || "page", target:target ?? S.widgets[0]?.name ?? ""}]});
  }

  function presets() {
    const host = $("#scene-templates");
    host.replaceChildren();
    const suggest = (title, result, values) => {
      const entry = button("", () => add({...values, name:title}), "plugin-jump");
      entry.append(el("span", "ps-fill", title), el("span", "dim", result), icon("m9 6 6 6-6 6"));
      entry.disabled = draft.shortcuts.length >= 33;
      host.append(entry);
    };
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
      suggest(title, text ? "顶部提醒" : page.title, {...condition(source, field),
        action:text ? "banner" : "page", target:text || page.name, enter:text ? 0 : field === "gpu" ? 10 : 2});
    }
    const focus = sources["focus.timer@1/builtin"];
    if (focus?.fields.includes("focusing")) {
      /** @type {any[]} */
      const steps = [{action:"status", target:"focus"}, {action:"banner", target:"专注开始"}];
      const timer = S.widgets.find(w => w.dependencies?.some(d => d.id === focus.contract && d.required));
      if (timer) steps.push({action:"wait", seconds:5}, {action:"page", target:timer.name});
      suggest("开始专注计时", steps.length + " 个步骤", {...condition(focus, "focusing"), steps, enter:0, exit:0});
    }
    $(".rule-presets").hidden = !host.children.length;
  }

  function draw() {
    const list = $("#rules-list");
    const count = draft.shortcuts.length;
    list.hidden = !count;
    list.replaceChildren();
    $("#rules-enabled").checked = draft.enabled;
    $("#rules-cooldown").value = draft.cooldown;
    $("#rule-count").textContent = count > 1 ? "靠上的指令优先执行" : "";
    $("#rule-add").disabled = count >= 33 || !Object.keys(sources).length;
    const move = async (from, to) => {
      if (to < 0 || to >= count) return;
      const shortcuts = draft.shortcuts.slice();
      shortcuts.splice(to, 0, shortcuts.splice(from, 1)[0]);
      const ok = await save({automation:{shortcuts}});
      list.children[ok ? to : from]?.querySelector(".sort-handle").focus();
    };
    listSorting?.destroy();
    listSorting = sortable(list, move);
    draft.shortcuts.forEach((rule, index) => {
      const row = el("div", "slot scene-row");
      const [title, subtitle] = describe(rule);
      const edit = button("", () => editor(rule, index), "slot-edit");
      const meta = el("span", "meta");
      meta.append(el("span", "name", title), el("span", "slot-sub", subtitle));
      edit.title = title + "\n" + subtitle;
      edit.append(symbol(rule.steps[0].action), meta);
      const toggle = el("label", "switch");
      const field = el("input");
      field.type = "checkbox";
      field.checked = rule.enabled;
      field.setAttribute("aria-label", title);
      field.onchange = async () => {
        const shortcuts = draft.shortcuts.slice();
        shortcuts[index] = {...rule, enabled:field.checked};
        const enabled = draft.enabled || (field.checked && !draft.shortcuts.some(r => r.enabled));
        await save({automation:{shortcuts, enabled}});
        list.children[index]?.querySelector("input").focus();
      };
      toggle.append(field, el("i"));
      if (count > 1) row.append(grip(title, index, move));
      row.append(edit, toggle);
      list.append(row);
    });
    $(".rule-presets").open = count <= 1;
    presets();
  }

  async function open() {
    const current = ++generation;
    draft = S.status.settings.automation;
    $("#rule-add").disabled = $("#rules-panel").inert = true;
    try {
      if (!draft?.shortcuts) throw new Error("请重启桌面应用以加载新版快捷指令服务");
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
      cooldown.onchange = () => save({automation:{cooldown:+cooldown.value}});
      $("#rules-enabled").onchange = e => save({automation:{enabled:e.target.checked}});
      $("#rule-add").onclick = () => add({...condition(Object.values(sources)[0]), steps:[]});
      draw();
      $("#rules-panel").inert = false;
    } catch (error) { toast(errMessage(error), true); }
  }
  return {open, close() {
    generation++;
    $("#scene-panel").close();
    listSorting?.destroy();
    listSorting = null;
  }};
})();
