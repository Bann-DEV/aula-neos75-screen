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
        const catalog = {
          plugins: [
            { ...pkg, id: "clock", name: "时间", pages: [{file: "dial.html"}], dependencies: [{id: "time"}] },
            { ...pkg, id: "local", name: "本机服务", bundled: true, consumers: ["dial"] }
          ],
          contracts: [{ id: "time", title: "本地时间", topic: "clock", replaceable: true,
            providers: [{ id: "builtin", name: "本机服务", plugin: "local", enabled: true }],
            consumers: [{ page: "dial", inherits: true }] }]
        };
        const api = async (_, route) => route === "/api/plugins" ? catalog : { links: [] };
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
        assert page.evaluate("() => { $('.plugin-jump').click(); return current(); }") == "time"
        assert page.evaluate("() => $$('#plugin-detail select').length") == 0
        assert page.evaluate("() => $('.plugin-entry[aria-current=page]').textContent") == "本地时间 · 本机服务"
        assert page.evaluate("() => { $('[data-plugin-tab=plugins]').click(); return search.value; }") == "表盘"
        assert page.evaluate("""() => {
          $('.plugin-jump').click();
          $('.plugin-jump').click();
          return [current(), search.value, $('.ps-page-copy').textContent];
        }""") == ["local", "", "表盘查看页面"]
        assert page.evaluate("() => { filter('不存在'); return !!$('.plugin-empty'); }")
        assert page.evaluate("() => { filter(''); return current(); }") == "local"
        assert page.evaluate("""() => {
          catalog.contracts[0].providers.push({id: "external", name: "网络时间", plugin: "clock"});
          pageServices.refreshCatalog();
          $('.plugin-jump').click();
          return [$$('#plugin-detail select').length, $$('.plugin-route .ps-page').length];
        }""") == [2, 1]
    finally:
        browser.close()
