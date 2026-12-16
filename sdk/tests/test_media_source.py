"""Native raster playback is a static page contract, independent of the page name."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlencode

import pytest
from PIL import Image

from neos75screen.live import library, media_source


def test_renamed_media_page_keeps_native_playback_and_options(tmp_path: Path) -> None:
    original = library.ROOT / "design" / "neos" / "neos_media.html"
    renamed = tmp_path / "gallery.html"
    renamed.write_bytes(original.read_bytes())
    assert library.page_attributes(renamed)["data-media-editor"] == "media"
    image = tmp_path / "旅行 & family.png"
    Image.new("RGB", (80, 60), "red").save(image)
    query = urlencode(dict(src=image, full=1, fit="contain", speed=1.5, fps=15, pill=0))
    widget = library.resolve([f"gallery?{query}"], dirs=[tmp_path])[0]
    assert media_source.resolve_local_src(widget) == image
    source = media_source.MediaSource(widget, image)
    assert source.full and source.fit == "contain" and not source.show_pill
    assert source.speed == 1.5 and source.max_fps == 15
    frame, _ = source.preview_frame("Page 7")
    assert frame.size == (480, 360) and frame.getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.parametrize("html", [
    '<body data-media-editor="media"></body>',
    '<body data-native-media="video"></body>',
    '<body><div data-native-media="raster"></div></body>',
    '<!-- <body data-native-media="raster"> --><body></body>',
])
def test_custom_page_shadowing_builtin_requires_explicit_opt_in(tmp_path: Path, html: str) -> None:
    custom = tmp_path / "neos_media.html"
    custom.write_text(html, encoding="utf-8")
    image = tmp_path / "photo.png"
    Image.new("RGB", (32, 32)).save(image)
    query = urlencode({"src": image, "data-native-media": "raster"})
    widget = library.resolve([f"neos_media?{query}"], dirs=[tmp_path])[0]
    assert widget.path == custom
    assert media_source.resolve_local_src(widget) is None


def test_declared_raster_page_falls_back_to_html_for_unsupported_sources(tmp_path: Path) -> None:
    page = tmp_path / "gallery.html"
    page.write_text('<body data-native-media="raster"></body>', encoding="utf-8")
    image = tmp_path / "local.png"
    Image.new("RGB", (32, 32)).save(image)
    video = tmp_path / "clip.mp4"
    svg = tmp_path / "art.svg"
    video.touch()
    svg.touch()
    assert media_source.resolve_local_src(library.Widget(page, urlencode({"src": image}))) == image
    assert media_source.resolve_local_src(library.Widget(page)) is None
    for src in ("", "https://example.org/art.png", image.as_uri(), video, svg, tmp_path / "missing.jpg"):
        assert media_source.resolve_local_src(library.Widget(page, urlencode({"src": src}))) is None


def test_strip_changes_invalidate_page_and_native_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = tmp_path / "design" / "neos" / "gallery.html"
    page.parent.mkdir(parents=True)
    page.write_bytes((library.ROOT / "design" / "neos" / "neos_media.html").read_bytes())
    strip = tmp_path / "design" / "official" / "jpg" / "page5_bg.jpg"
    strip.parent.mkdir(parents=True)
    monkeypatch.setattr(library, "ROOT", tmp_path)
    monkeypatch.setattr(media_source, "_STRIP_CACHE", None)
    image = tmp_path / "photo.png"
    Image.new("RGB", (32, 32)).save(image)
    source = media_source.MediaSource(library.Widget(page, urlencode({"src": image})), image)
    stamp = library.page_stamp(page)
    assert source.preview_frame()[0].getpixel((30, 55)) == (0, 0, 0)
    # Hold the size, then the timestamp constant to check both parts of the cache key.
    for color, seconds, size in [("red", 10, 2048), ("blue", 20, 2048), ("lime", 20, 4096)]:
        Image.new("RGB", (8, 8), color).save(strip)
        with strip.open("ab") as f:
            f.truncate(size)
        os.utime(strip, (seconds, seconds))
        updated = library.page_stamp(page)
        assert updated != stamp
        stamp = updated
        source.reload()
        with Image.open(strip) as background:
            assert source.preview_frame()[0].getpixel((30, 55)) == background.getpixel((0, 0))
