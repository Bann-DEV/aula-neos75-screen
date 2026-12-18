"""Exercise the desktop plugin directory with the real renderer and a local catalog."""
from pathlib import Path

import pytest

from neos75screen.live import cdp


def test_plugin_navigation(tmp_path):
    try:
        cdp.find_browser()
    except cdp.CDPError:
        pytest.skip("Chromium not installed")

    renderer = Path(__file__).resolve().parents[2] / "app" / "renderer"
    html = (renderer / "index.html").read_text(encoding="utf-8")
    view = html.split('<section class="view" data-view="plugins">', 1)[1].split("<!--", 1)[0]
    path = tmp_path / "plugins.html"
    path.write_text(f"""<!doctype html><meta charset="utf-8">
        <link rel="stylesheet" href="{(renderer / 'styles.css').as_uri()}">
        <section class="view active" data-view="plugins">{view}
        <div id="drawer-service"></div>
        <script src="{(renderer / 'plugin-workspace.js').as_uri()}"></script>
        <script src="{(renderer / 'page-services.js').as_uri()}"></script>
        <script>""" + """
        const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
        const el = (tag, cls, text) => Object.assign(document.createElement(tag),
          { className: cls || "", textContent: text || "" });
        const icon = () => el("span"), thumb = () => el("span", "thumb"), previewUrl = () => "";
        const S = { base: true, pages: [], widgets: [{ name: "dial", title: "表盘" }] };
        const widget = name => S.widgets.find(w => w.name === name);
        const pkg = { version: "1", host: {}, pages: [], services: [], consumers: [], dependencies: [] };
        const dep = { id: "time", page: "dial", provider: "local", source: "builtin",
          required: true, state: "ready", inherits: true, selected: "" };
        const catalog = {
          plugins: [
            { ...pkg, id: "clock", name: "时间", pages: [{file: "dial.html"}], dependencies: [dep] },
            { ...pkg, id: "local", name: "本机服务", bundled: true, consumers: ["dial"] }
          ],
          contracts: [{ id: "time", title: "本地时间", topic: "clock", replaceable: true,
            providers: [{ id: "builtin", name: "本机服务", plugin: "local", enabled: true }],
            consumers: [dep] }]
        };
        const calls = [];
        const api = async (method, route, body) => {
          if (method === "PUT") calls.push([route, body]);
          return route === "/api/plugins" ? catalog : { links: [] };
        };
        function loadCapabilities() { calls.push("load"); }
        function toast() {}
        const openPage = () => pageServices.mount("drawer-service", {
          name: "dial", plugin: "clock", dependencies: [dep]
        });
        const search = $("#plugin-query");
        function filter(value) {
          search.value = value;
          search.dispatchEvent(new Event("input"));
        }
        function key(value) {
          document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: value, bubbles: true }));
        }
        const current = () => $("#plugin-list [aria-current=page]")?.dataset.entry;
        pageServices.pluginsView(true);
        </script>""", encoding="utf-8")
    browser = cdp.launch(["--allow-file-access-from-files"])
    try:
        page = browser.new_page(width=1120, height=720)
        page.goto(path.as_uri())
        assert page.evaluate("() => current()") == "clock"
        assert page.evaluate("() => { search.focus(); key('ArrowDown'); key('ArrowDown'); return current(); }") == "local"
        assert page.evaluate("() => { filter('表盘'); return $('#plugin-detail article').dataset.plugin; }") == "clock"
        assert page.evaluate("""() => {
          const preview = $('.ps-page');
          pageServices.refreshCatalog();
          return preview === $('.ps-page') && $('#plugin-list').getBoundingClientRect().right
            <= $('#plugin-detail').getBoundingClientRect().left;
        }""")
        assert page.evaluate("""() => {
          $('.plugin-management').open = true;
          $('.plugin-jump').click();
          return [current(), search.value, $('.ps-page-copy').textContent,
            $('#plugin-detail select') === null, calls.shift()];
        }""") == ["local", "", "表盘查看页面", True, "load"]
        assert page.evaluate("() => { filter('不存在'); return !!$('.plugin-empty'); }")
        assert page.evaluate("() => { filter(''); return current(); }") == "local"
        assert page.evaluate("""() => {
          const settings = $('#cap-weather-city');
          catalog.contracts[0].topic = "weather";
          pageServices.refreshCatalog();
          settings.value = "上海";
          filter("不存在");
          filter("");
          return [$('#plugin-detail #cap-weather-city') === settings, settings.value,
            $$('#plugin-detail [data-cap]').length, $('#plugin-detail select') === null];
        }""") == [True, "上海", 1, True]
        assert page.evaluate("""() => {
          catalog.contracts[0].providers.push({id: "external", name: "网络时间", plugin: "clock", enabled: true});
          pageServices.refreshCatalog();
          openPage();
          return [$$('#plugin-detail select').length, $$('#drawer-service select').length,
            $('.page-sources').open, $('#drawer-service select').options.length];
        }""") == [1, 1, False, 3]
        assert page.evaluate("""async () => {
          const page = $('#drawer-service select');
          window.confirm = () => false;
          page.value = "external";
          await page.onchange();
          return [page.value, calls.length];
        }""") == ["", 0]
        assert page.evaluate("""async () => {
          window.confirm = () => true;
          for (const select of [$('#plugin-detail select'), $('#drawer-service select')]) {
            select.value = "external";
            await select.onchange();
          }
          return calls.splice(0);
        }""") == [["/api/plugins/sources", {"capability": "time", "source": "external", "consumer": name}]
                  for name in ("builtin", "dial")]
        assert page.evaluate("""async () => {
          catalog.contracts[0].providers.pop();
          Object.assign(dep, { state: "restricted", inherits: false, source: null, provider: null });
          pageServices.event({type:"plugins"});
          await new Promise(r => setTimeout(r, 0));
          const grant = $('.page-sources button');
          grant.click();
          return [$$('select').length, $('.page-sources').open, grant.textContent, calls[0]];
        }""") == [0, True, "允许读取", ["/api/plugins/sources",
                 {"capability": "time", "source": "builtin", "consumer": "dial"}]]
    finally:
        browser.close()
