"""Runtime behavior follows page inputs, including renamed and custom pages."""
from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path
from urllib.parse import urlencode

import pytest
from PIL import Image

from neos75screen.live import cdp, feeds, library, render
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import catalog, preview


class Tab:
    closed = False

    def goto(self, url, **kwargs):
        self.url = url

    def evaluate(self, script, *args):
        return 0

    def close(self):
        self.closed = True


def test_attributes_are_static_and_not_inferred_from_the_name(tmp_path):
    path = tmp_path / "neos_photo.html"
    path.write_text("""<!-- <body data-media-editor="media"> -->
        <script>const fake = '<body data-native-media="raster">'</script>
        <BODY DATA-FPS = '15' data-max-fps=32 data-feeds='traffic'
              data-quality=80 data-status=off></BODY>""", encoding="utf-8")
    entry = catalog.describe(path.stem, path)
    assert entry["media_editor"] == entry["native_media"] == ""
    assert entry["fps"] == 15 and entry["max_fps"] == 32 and entry["quality"] == 80
    assert entry["feeds"] == ["traffic"] and not entry["status_bar"]
    path.write_text('<body data-media-editor="image">', encoding="utf-8")
    renamed = catalog.describe("custom_name", path)
    assert renamed["media_editor"] == "image"
    assert [opt["key"] for opt in renamed["options"]] == ["src", "full", "fit", "pill"]
    assert catalog.describe("other", library.resolve(["neos_media"])[0].path)["media_editor"] == "media"


def test_dependencies_refresh_only_consumers_and_all_their_slots(tmp_path, monkeypatch):
    path = tmp_path / "panel.html"
    path.write_text("""<link rel="stylesheet" href="skin.css?v=2">
        <body data-watch="tile.webp, extra/clock.dat"><img src="first%20image.png#fragment">
        <script src="./paint.js"></script><script src="https://invalid.example/file.js"></script>
        <!-- <img src="ignore.png"> --></body>""", encoding="utf-8")
    other = tmp_path / "second.html"
    other.write_text("<body>separate</body>", encoding="utf-8")
    a, b = library.Widget(path), library.Widget(other)
    previewer = preview.Previewer()
    runner = WidgetRunner([a, b, a], out_dir=tmp_path)
    tabs = {a: Tab(), b: Tab()}
    runner._file_stamps = {w: runner._file_stamp(w.path) for w in tabs}
    calls = []
    monkeypatch.setattr(runner, "_open", lambda *args: calls.append(args[1]))

    def keys():
        return [previewer._key(w, None, {}) for w in (a, b)]

    previous = keys()
    for asset in ("paint.js", "skin.css", "first image.png", "tile.webp", "extra/clock.dat", "ignore.png"):
        dest = tmp_path / asset
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(b"new")
        runner._file_check_at -= 5
        expected = asset != "ignore.png"
        assert runner._reload_edited_tabs(tabs) is expected
        current = keys()
        assert (previous[0] != current[0]) is expected and previous[1] == current[1]
        assert calls == ([a] if expected else [])
        assert set(runner._cache_due) == ({0, 2} if expected else set())
        previous = current
        runner._cache_due.clear()
        calls.clear()


def test_switch_renderer_without_restarting_the_service(tmp_path, monkeypatch):
    class Browser:
        closed = False

        def new_page(self):
            return Tab()

        def close(self):
            self.closed = True

    monkeypatch.setattr(render, "launch", lambda *args: Browser())
    page, src = tmp_path / "mine.html", tmp_path / "source.png"
    Image.new("RGB", (12, 12)).save(src)
    widget = library.Widget(page, urlencode({"src": src}))
    runner = WidgetRunner([widget], out_dir=tmp_path, log=lambda *a: None)
    tabs, sources = {}, {}
    page.write_text("<body>overlay</body>", encoding="utf-8")
    browser = runner._sync_tabs(None, tabs, sources)
    original = tabs[widget]

    def refresh(browser):
        runner._file_check_at -= 5
        assert runner._reload_edited_tabs(tabs, sources)
        return runner._sync_tabs(browser, tabs, sources)

    page.write_text('<body data-native-media="raster"></body>', encoding="utf-8")
    assert refresh(browser) is None
    assert original.closed and browser.closed and not tabs and widget in sources
    src.unlink()
    browser = refresh(None)
    assert widget in tabs and not sources
    Image.new("RGB", (7, 7)).save(src)
    assert refresh(browser) is None and widget in sources
    page.write_text("<body>back to HTML</body>", encoding="utf-8")
    assert refresh(None) and widget in tabs and not sources


def test_native_warmup_and_refresh_work_without_a_browser(tmp_path, monkeypatch):
    src, page = tmp_path / "still.png", tmp_path / "simple.html"
    Image.new("RGB", (12, 12), "red").save(src)
    page.write_text('<body data-native-media="raster">', encoding="utf-8")
    entry = "simple?" + urlencode({"src": src, "full": 1})
    p = preview.Previewer(tmp_path / "cache", [tmp_path])
    jobs = []
    submit = p._submit

    def capture(*args) -> Future:
        job = submit(*args)
        jobs.append(job)
        return job

    monkeypatch.setattr(p, "_submit", capture)
    monkeypatch.setattr(render, "launch", lambda *_: pytest.fail("unexpected HTML renderer"))
    try:
        assert p.warm([(entry, "Page 7")]) == 1
        first = jobs[0].result(3)
        p.close()  # wait for the disk callback
        assert first.startswith(b"\x89PNG") and p.warm([(entry, "Page 7")]) == 0
        monkeypatch.setattr(preview, "REFRESH_S", -1)
        assert p.render(entry) == first
        assert len(jobs) == 2 and jobs[1].result(3) == first
    finally:
        p.close()


def test_preview_inputs_are_independent_of_live_data_and_authorization(tmp_path):
    custom = tmp_path / "custom.html"
    custom.write_text('<body data-preview-fields="temp, cpu" data-preview-feeds="traffic">', encoding="utf-8")
    hub = feeds.FeedHub()
    runner = WidgetRunner([custom, tmp_path / "old.html", library.resolve(["neos_clock"])[0]],
                          out_dir=tmp_path, feeds=hub)
    a, old, clock = runner.pages
    for page in runner.pages:
        runner._read_page_attrs(Tab(), page)
    runner._resolve_widget_feeds(a, "traffic agent weather")
    runner._resolve_widget_feeds(old, "traffic")
    runner._warm = False

    def changed(t, **data):
        runner._cache_due.clear()
        runner._changed_previews(data, {}, t)
        return set(runner._cache_due)

    changed(1, title="A", cpu=3)
    assert changed(2, title="B", cpu=3) == {1}
    assert changed(3, title="B", cpu=7) == {0}
    hub.publish_system("traffic", {"down": 1})
    assert changed(4, title="B", cpu=7) == {0}
    hub.push_external("agent", {"source": "test", "state": "running", "title": "demo"})
    assert changed(5, title="B", cpu=7) == set()
    runner._wake.clear()
    runner.wake_for_feed("agent")
    assert not runner._wake.is_set()
    runner.wake_for_feed("weather")
    assert runner._wake.is_set()
    runner.index = 2
    runner._wake.clear()
    runner.wake_for_feed("weather")
    assert not runner._wake.is_set()
    runner.wake_for_feed("traffic")
    assert runner._wake.is_set()
    delta, _ = runner._build_feed_delta(Tab(), a)
    assert delta["agent"]["state"] == "unauthorized" and "weather" in delta


def test_async_setup_and_preview_paint_on_arbitrary_html(tmp_path):
    try:
        cdp.find_browser()
    except cdp.CDPError:
        pytest.skip("Chromium not installed")
    path = tmp_path / "own.html"
    path.write_text("""<body><script>
        window.neos75Ready = new Promise(r => setTimeout(() => {
            window.neos75Update = d => {
                const img = new Image();
                img.src = 'tile.png';
                document.body.appendChild(img);
            };
            r();
        }, 80));
    </script>""", encoding="utf-8")
    Image.new("RGB", (12, 7)).save(tmp_path / "tile.png")
    browser = cdp.launch(["--allow-file-access-from-files"])
    try:
        page = browser.new_page()
        render.open_widget(page, path.as_uri())
        render.update_widget(page, {})
        render.wait_for_paint(page)
        assert page.evaluate("() => document.images[0].naturalWidth") == 12
    finally:
        browser.close()
