"""Offline tests for album artwork normalization, accent extraction, cross-platform providers,
incremental per-tab artwork delivery, universal style variants, in-place option hot-swap,
and `cycle_style` knob action."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from neos75screen import knobmap
from neos75screen.live import _artwork, library
from neos75screen.live.platform_win import WindowsMediaSource
from neos75screen.live.providers import ExternalMedia, MediaClock, MediaProvider
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import catalog
from neos75screen.service.engine import Engine


def _png_bytes(color: tuple[int, ...], size: tuple[int, int] = (320, 320), mode: str = "RGB") -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _data_url(raw: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


# --- _artwork normalization & accent extraction -----------------------------------------------------

def test_normalize_artwork_resizes_composites_alpha_and_caches():
    raw = _png_bytes((220, 48, 108, 255), size=(600, 400), mode="RGBA")
    art1 = _artwork.normalize_artwork_bytes(raw)
    art2 = _artwork.normalize_artwork_bytes(raw)
    assert art1 is not None and art1 == art2
    assert len(art1.artwork_id) == 12
    assert art1.data_url.startswith("data:image/jpeg;base64,")
    decoded = Image.open(io.BytesIO(base64.b64decode(art1.data_url.split(",", 1)[1])))
    assert decoded.mode == "RGB"
    assert max(decoded.size) == _artwork.ARTWORK_MAX_DIM
    assert decoded.size == (480, 320)
    # Vivid crimson input produces a reddish accent color (R clearly dominates G and B).
    r = int(art1.color[1:3], 16)
    g = int(art1.color[3:5], 16)
    b = int(art1.color[5:7], 16)
    assert r > g + 40 and r > b


def test_extract_accent_monochrome_falls_back_to_metallic_silver():
    mono = Image.new("RGB", (64, 64), (200, 200, 200))
    mono.putpixel((0, 0), (255, 0, 0))  # 1-pixel noise must not hijack monochrome cover
    assert _artwork.extract_accent_color(mono) == _artwork.DEFAULT_ACCENT


def test_normalize_artwork_rejects_corrupt_oversized_and_remote_urls():
    assert _artwork.normalize_artwork_bytes(b"") is None
    assert _artwork.normalize_artwork_bytes(b"not an image") is None
    assert _artwork.normalize_artwork_bytes(b"\x00" * (_artwork.MAX_ARTWORK_RAW_BYTES + 1)) is None
    assert _artwork.normalize_artwork_b64("https://example.com/a.jpg") is None
    assert _artwork.normalize_artwork_b64("file:///etc/passwd") is None


# --- MediaClock & ExternalMedia artwork lifecycle ---------------------------------------------------

def test_media_clock_preserves_same_track_artwork_and_clears_on_track_change():
    mono = [100.0]
    clock = MediaClock(now=lambda: mono[0])
    red_png = _png_bytes((210, 50, 80), size=(128, 128))
    blue_png = _png_bytes((40, 120, 230), size=(128, 128))

    clock.update({"title": "Song 1", "artist": "A", "album": "X", "app": "Music", "source": "s",
                  "playing": True, "pos": 10, "dur": 200, "artwork_bytes": red_png})
    s1 = clock.snapshot()
    assert s1["artwork"].startswith("data:image/jpeg;base64,")
    assert s1["artwork_id"] and s1["artwork_color"].startswith("#")

    # Periodic heartbeat for the same track without artwork payload keeps existing artwork.
    mono[0] += 1.0
    clock.update({"title": "Song 1", "artist": "A", "album": "X", "app": "Music", "source": "s",
                  "playing": True, "pos": 11, "dur": 200, "artwork_id": s1["artwork_id"]})
    s2 = clock.snapshot()
    assert s2["artwork"] == s1["artwork"] and s2["artwork_id"] == s1["artwork_id"]

    # New track without artwork immediately clears old cover so tracks never bleed artwork.
    clock.update({"title": "Song 2", "artist": "B", "album": "Y", "app": "Music", "source": "s",
                  "playing": True, "pos": 0, "dur": 180})
    s3 = clock.snapshot()
    assert s3["artwork"] == "" and s3["artwork_id"] == "" and s3["artwork_color"] == ""

    # Late-arriving artwork for Song 2 populates cleanly.
    clock.update({"title": "Song 2", "artist": "B", "album": "Y", "app": "Music", "source": "s",
                  "playing": True, "pos": 1, "dur": 180, "artwork_b64": base64.b64encode(blue_png).decode()})
    s4 = clock.snapshot()
    assert s4["artwork_id"] and s4["artwork_id"] != s1["artwork_id"]

    # Explicit empty artwork clears it even on the same track.
    clock.update({"title": "Song 2", "artist": "B", "album": "Y", "app": "Music", "source": "s",
                  "playing": True, "pos": 2, "dur": 180, "artwork_b64": ""})
    assert clock.snapshot()["artwork"] == ""


def test_media_provider_artwork_grace_prevents_coverless_flash_on_track_switch():
    """Unified fix for macOS Apple Music / MediaRemote / Windows SMTC emitting title before artwork."""
    mono = [100.0]
    provider = MediaProvider(now=lambda: mono[0], artwork_sources=(), artwork_grace_s=1.5)
    red_png = _png_bytes((210, 50, 80), size=(128, 128))
    blue_png = _png_bytes((40, 120, 230), size=(128, 128))

    # 1. Track A is playing with artwork.
    provider._publish({"title": "Song A", "artist": "Art", "album": "Alb1", "app": "Apple Music",
                       "source": "com.apple.Music", "playing": True, "pos": 10, "dur": 200,
                       "artwork_b64": base64.b64encode(red_png).decode()}, "ok")
    s1 = provider.snapshot()
    assert s1["title"] == "Song A" and s1["artwork_id"]

    # 2. Switch to Track B arrives with empty artwork first (Apple Music fetching streaming art).
    mono[0] += 0.2
    provider._publish({"title": "Song B", "artist": "Art", "album": "Alb2", "app": "Apple Music",
                       "source": "com.apple.Music", "playing": True, "pos": 0, "dur": 180,
                       "artwork_id": "", "artwork_b64": ""}, "ok")
    s_hold = provider.snapshot()
    assert s_hold["title"] == "Song A" and s_hold["artwork_id"] == s1["artwork_id"]

    # 3. 0.4 s later, Track B's real cover arrives -> atomic commit of Track B + blue cover (zero flash!).
    mono[0] += 0.4
    provider._publish({"title": "Song B", "artist": "Art", "album": "Alb2", "app": "Apple Music",
                       "source": "com.apple.Music", "playing": True, "pos": 0.4, "dur": 180,
                       "artwork_b64": base64.b64encode(blue_png).decode()}, "ok")
    s2 = provider.snapshot()
    assert s2["title"] == "Song B" and s2["artwork_id"] and s2["artwork_id"] != s1["artwork_id"]

    # 4. Track C truly has no cover at all -> held during grace window, then cleanly promoted after 1.5 s.
    mono[0] += 1.0
    provider._publish({"title": "Song C", "artist": "Local", "album": "", "app": "Apple Music",
                       "source": "com.apple.Music", "playing": True, "pos": 0, "dur": 150,
                       "artwork_id": "", "artwork_b64": ""}, "ok")
    assert provider.snapshot()["title"] == "Song B"
    assert provider.snapshot()["artwork_id"] == s2["artwork_id"]
    # Returning to Song B before expiry cancels the pending hold and keeps Song B's cover intact.
    mono[0] += 0.3
    provider._publish({"title": "Song B", "artist": "Art", "album": "Alb2", "app": "Apple Music",
                       "source": "com.apple.Music", "playing": True, "pos": 1.7, "dur": 180,
                       "artwork_id": s2["artwork_id"]}, "ok")
    assert provider.snapshot()["title"] == "Song B" and provider.snapshot()["artwork_id"] == s2["artwork_id"]

    # Retry Song C and let the 1.5 s grace expire -> promotes cleanly to coverless fallback.
    mono[0] += 0.5
    provider._publish({"title": "Song C", "artist": "Local", "album": "", "app": "Apple Music",
                       "source": "com.apple.Music", "playing": True, "pos": 0, "dur": 150,
                       "artwork_id": "", "artwork_b64": ""}, "ok")
    mono[0] += 1.6
    s3 = provider.snapshot()
    assert s3["title"] == "Song C" and s3["artwork"] == "" and s3["artwork_id"] == ""

    # 5. Stopping / quitting player still clears immediately with zero delay.
    provider._publish(None, "not_running")
    assert not provider.snapshot()["has_media"]


def test_external_media_push_validates_and_normalizes_artwork():
    ext = ExternalMedia()
    raw = _png_bytes((60, 180, 140), size=(120, 120))
    ext.push({"title": "Ext Track", "artist": "Ext", "playing": True, "artwork": _data_url(raw)})
    snap = ext.snapshot()
    assert snap["artwork"].startswith("data:image/jpeg;base64,")
    assert snap["artwork_id"] and snap["artwork_color"].startswith("#")

    with pytest.raises(ValueError, match="data:image"):
        ext.push({"title": "Bad", "artwork": "https://example.com/cover.jpg"})
    with pytest.raises(ValueError, match="无法解码"):
        ext.push({"title": "Corrupt", "artwork": "data:image/png;base64,bm90YW5pbWFnZQ=="})


# --- Windows SMTC thumbnail extraction & retry behavior --------------------------------------------

def test_windows_smtc_reads_thumbnail_once_per_track_and_retries_late_cover():
    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    src = WindowsMediaSource(utc_now=lambda: t0)
    raw = _png_bytes((220, 130, 40), size=(100, 100))
    reads = [0]
    thumb_data: list[bytes | None] = [None]

    class FakeStream:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self.closed = False

        def read_bytes(self) -> bytes:
            return self._payload

        def close(self) -> None:
            self.closed = True

    class FakeThumb:
        async def open_read_async(self):
            reads[0] += 1
            if thumb_data[0] is None:
                return None
            return FakeStream(thumb_data[0])

    def make_session(title: str):
        props = SimpleNamespace(title=title, artist="Artist", album_title="Album", thumbnail=FakeThumb())
        info = SimpleNamespace(playback_status=4, playback_rate=1.0)
        tl = SimpleNamespace(start_time=timedelta(0), end_time=timedelta(seconds=200),
                             position=timedelta(seconds=10), last_updated_time=t0)

        async def try_get_media_properties_async():
            return props

        return SimpleNamespace(source_app_user_model_id="Spotify.exe",
                               get_playback_info=lambda: info,
                               get_timeline_properties=lambda: tl,
                               try_get_media_properties_async=try_get_media_properties_async)

    mgr_a = SimpleNamespace(get_sessions=lambda: [make_session("Track A")],
                            get_current_session=lambda: make_session("Track A"))
    # Attempt 1: thumbnail not populated yet.
    row1 = asyncio.run(src.sample(mgr_a))
    assert "artwork_bytes" not in row1 and reads[0] == 1

    # Attempt 2: thumbnail arrives late -> read and resolved!
    thumb_data[0] = raw
    row2 = asyncio.run(src.sample(mgr_a))
    assert row2["artwork_bytes"] == raw and reads[0] == 2

    # Attempt 3: same track steady poll -> thumbnail NOT re-read!
    row3 = asyncio.run(src.sample(mgr_a))
    assert "artwork_bytes" not in row3 and reads[0] == 2

    # Track changes -> thumbnail IS read once for the new track (even if same album art).
    mgr_b = SimpleNamespace(get_sessions=lambda: [make_session("Track B")],
                            get_current_session=lambda: make_session("Track B"))
    row4 = asyncio.run(src.sample(mgr_b))
    assert row4["artwork_bytes"] == raw and reads[0] == 3


# --- macOS Swift SystemMediaReader diff + artwork test ---------------------------------------------

@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("xcrun"), reason="needs macOS Swift")
def test_mac_system_media_reader_diff_and_artwork_compression():
    native = Path(__file__).resolve().parents[2] / "native/macos"
    media_player_src = native / "MediaPlayer.swift"
    system_media_src = native / "SystemMedia.swift"
    raw_b64 = base64.b64encode(_png_bytes((230, 60, 110), size=(600, 600))).decode("ascii")
    harness = f"""
import Foundation
func shouldStop(_ ms: Int32 = 0) -> Bool {{ return true }}
func jsonLine(_ value: JSON) throws {{}}

// A snapshot containing base64 artwork can be much larger than the pipe buffer.
let large = runTool("/usr/bin/perl", ["-e", "print 'x' x 524288"], timeout: 3)
precondition(large?.status == 0 && large?.stdout.count == 524288)
let stalled = runTool("/usr/bin/perl", ["-e", "sleep 5"], timeout: 0.2)
precondition(stalled == nil)

let reader = SystemMediaReader()
let img = "{raw_b64}"
let r1 = reader.row(["title": "Song 1", "artist": "YOASOBI", "album": "THE BOOK", "playing": true,
                     "durationMicros": 240_000_000, "elapsedTimeMicros": 10_000_000,
                     "bundleIdentifier": "com.apple.Music", "artworkData": img], diff: false)
let r2 = reader.row(["playing": false, "elapsedTimeMicros": 25_000_000], diff: true)
let hb = reader.currentRow()!
let r3 = reader.row(["title": "Song 2", "artist": "YOASOBI", "album": "THE BOOK", "playing": true,
                     "durationMicros": 200_000_000, "elapsedTimeMicros": 0,
                     "bundleIdentifier": "com.apple.Music", "artworkData": img], diff: false)
let r4 = reader.row(["title": "Song 3", "artist": "None", "album": "", "playing": true,
                     "bundleIdentifier": "com.apple.Music"], diff: false)
for row in [r1, r2, hb, r3, r4] {{
    print(String(decoding: try JSONSerialization.data(withJSONObject: row), as: UTF8.self))
}}
"""
    digest = hashlib.sha256(
        media_player_src.read_bytes() + b"\0" + system_media_src.read_bytes() + b"\0" + harness.encode()
    ).hexdigest()[:16]
    cache_dir = Path(tempfile.gettempdir()) / "neos75-swift-test-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    exe = cache_dir / f"system-media-{digest}"
    if not exe.is_file():
        with tempfile.TemporaryDirectory() as tmp:
            main_swift = Path(tmp) / "main.swift"
            main_swift.write_text(harness, encoding="utf-8")
            subprocess.run(["xcrun", "swiftc", "-O", str(media_player_src), str(system_media_src),
                            str(main_swift), "-o", str(exe)], check=True)
    out = subprocess.check_output([str(exe)], text=True).strip().splitlines()
    r1, r2, hb, r3, r4 = [json.loads(line) for line in out]
    assert r1["artwork_id"] and len(r1["artwork_b64"]) > 100
    jpeg = base64.b64decode(r1["artwork_b64"])
    assert Image.open(io.BytesIO(jpeg)).size == (480, 480)
    provider = MediaProvider()
    provider._publish(r1, "ok")
    assert base64.b64decode(provider.snapshot()["artwork"].split(",")[1]) == jpeg
    assert r2["playing"] is False and r2["title"] == "Song 1" and "artwork_b64" not in r2
    assert r2["artwork_id"] == r1["artwork_id"]
    assert "artwork_b64" not in hb and hb["artwork_id"] == r1["artwork_id"]
    # New song on the same album re-emits artwork_b64 once so MediaClock never drops the cover.
    assert r3["title"] == "Song 2" and r3["artwork_b64"] == r1["artwork_b64"]
    # Song with no artwork clears artwork_b64 explicitly.
    assert r4["artwork_id"] == "" and r4["artwork_b64"] == ""


# --- Universal variants catalog, incremental runner delivery & in-place hot-swap --------------------

def test_catalog_variants_explicit_quick_and_inferred(tmp_path):
    # 1. Built-in music pages expose quick variants.
    by_name = {w["name"]: w for w in catalog.widgets()}
    assert [v["label"] for v in by_name["neos_player"]["variants"]] == ["半出黑胶", "精装方封", "原版"]
    assert catalog.active_variant_label({}, by_name["neos_player"]) == "半出黑胶"
    assert [v["label"] for v in by_name["neos_hifi_player"]["variants"]] == ["显示封面", "原版"]
    tape = by_name["neos_cassette"]
    assert [(o["type"], o["label"]) for o in tape["options"]] == [("bool", "显示封面"), ("bool", "封面取色")]
    assert [v["label"] for v in tape["variants"]] == ["封面＋取色", "仅封面", "仅取色", "原版"]
    assert [v["label"] for v in by_name["neos_cover"]["variants"]] == ["封面流", "大封套", "黑胶唱盘"]
    assert catalog.active_variant_label({}, by_name["neos_cover"]) == "封面流"
    assert catalog.cycle_entry_variant("neos_cover") == ("neos_cover?style=stage", "大封套")
    assert catalog.cycle_entry_variant("neos_cover?style=stage") == ("neos_cover?style=platter", "黑胶唱盘")
    assert catalog.cycle_entry_variant("neos_cover?style=platter") == ("neos_cover", "封面流")
    # Complex multi-option media page stays clean (no unrequested variants).
    assert by_name["neos_media"]["variants"] == []

    # 2. Custom page with multi-key combo `neos75:variants` (Apple Watch style).
    combo = tmp_path / "watch_face.html"
    combo.write_text("""<!doctype html><html><head>
<meta name="neos75:title" content="表盘">
<meta name="neos75:options" content='[{"key":"theme","type":"select","default":"dark","choices":[["dark","暗"],["light","亮"]]},{"key":"sec","type":"bool","on":"1","off":"","default":false},{"key":"label","type":"text","default":"HOME"}]'>
<meta name="neos75:variants" content='[{"label":"静谧暗夜","options":{"theme":"dark","sec":""}},{"label":"精密秒针","options":{"theme":"light","sec":"1"}}]'>
</head><body></body></html>""", encoding="utf-8")
    info = catalog.describe("watch_face", combo, [tmp_path])
    assert [v["label"] for v in info["variants"]] == ["静谧暗夜", "精密秒针"]
    # Applying combo preset preserves unrelated `label=STUDIO` and drops default keys.
    e1 = catalog.apply_variant("watch_face?label=STUDIO", info["variants"][1], info)
    assert e1 == "watch_face?label=STUDIO&theme=light&sec=1"
    e2 = catalog.apply_variant(e1, info["variants"][0], info)
    assert e2 == "watch_face?label=STUDIO"

    # 3. Custom page with zero-config inferred `theme` select (no explicit `quick` or `variants`).
    inferred = tmp_path / "auto_style.html"
    inferred.write_text("""<!doctype html><html><head>
<meta name="neos75:options" content='[{"key":"theme","type":"select","default":"a","choices":[["a","经典"],["b","霓虹"]]}]'></head><body></body></html>""",
                        encoding="utf-8")
    inf_info = catalog.describe("auto_style", inferred, [tmp_path])
    assert [v["label"] for v in inf_info["variants"]] == ["经典", "霓虹"]

    # 4. Cycling variants wraps around cleanly and omits default query params.
    cycled1 = catalog.cycle_entry_variant("neos_player")
    assert cycled1 == ("neos_player?cover=card", "精装方封")
    assert catalog.cycle_entry_variant("neos_player?cover=vinyl") == cycled1
    cycled2 = catalog.cycle_entry_variant("neos_player?cover=card")
    assert cycled2 == ("neos_player?cover=off", "原版")
    cycled3 = catalog.cycle_entry_variant("neos_player?cover=off")
    assert cycled3 == ("neos_player", "半出黑胶")


def test_cassette_presets_cycle_and_expand_old_options():
    entry = "neos_cassette"
    for expected, label in (("?tint=0", "仅封面"), ("?cover=0", "仅取色"),
                            ("?cover=0&tint=0", "原版"), ("", "封面＋取色")):
        assert catalog.cycle_entry_variant(entry) == ("neos_cassette" + expected, label)
        entry = "neos_cassette" + expected
        assert catalog.selection([entry])[0]["variant_label"] == label
    for legacy, cover, tint, label in (("theme", "1", "1", "封面＋取色"), ("stamp", "1", "0", "仅封面"),
                                        ("off", "0", "0", "原版"), ("off&tint=1", "0", "1", "仅取色")):
        old = "neos_cassette?cover=" + legacy
        page = catalog.selection([old])[0]
        assert page["entry"] == old and page["options"] == {"cover": cover, "tint": tint}
        assert page["variant_label"] == label
    assert catalog.cycle_entry_variant("neos_cassette?cover=stamp&label=A") == ("neos_cassette?cover=0&label=A", "仅取色")
    assert catalog.selection(["neos_player?cover=off"])[0]["options"] == {"cover": "off"}


def test_runner_incremental_artwork_and_inplace_option_hotswap(monkeypatch, tmp_path):
    pages = library.resolve(["neos_player", "neos_clock"])
    runner = WidgetRunner(pages=pages, out_dir=tmp_path)

    sent: list[dict] = []
    monkeypatch.setattr("neos75screen.live.render.update_widget", lambda page, data: sent.append(dict(data)))

    class FakeTab:
        def __init__(self) -> None:
            self.evals: list[tuple[str, object]] = []

        def evaluate(self, fn: str, arg=None):
            self.evals.append((fn, arg))
            return None

    tab0, tab1 = FakeTab(), FakeTab()
    # Incremental artwork: first frame sends data URL, second frame with same ID omits it, clear sends "".
    runner._update_tab(tab0, {"title": "A", "artwork_id": "abc123", "artwork": "data:image/jpeg;base64,AAA"})
    runner._update_tab(tab0, {"title": "A", "artwork_id": "abc123", "artwork": "data:image/jpeg;base64,AAA"})
    runner._update_tab(tab0, {"title": "B", "artwork_id": "", "artwork": ""})
    assert sent[0]["artwork"] == "data:image/jpeg;base64,AAA"
    assert "artwork" not in sent[1]
    assert sent[2]["artwork"] == ""

    # In-place option hot-swap: preserves tab1 cache, calls neos75SetOptions on tab0, never reloads tab0.
    tabs = {pages[0]: tab0, pages[1]: tab1}
    runner._live_options.add(pages[0])
    runner._cached = {0: 100.0, 1: 100.0}
    runner._cache_jpeg = {0: (b"k0", b"j0"), 1: (b"k1", b"j1")}
    new_pages = library.resolve(["neos_player?cover=card", "neos_clock"])
    assert runner._can_update_options_inplace(pages, new_pages, tabs, {})
    runner._apply_inplace_option_updates(new_pages, tabs)
    assert runner.pages == new_pages
    assert tabs[new_pages[0]] is tab0
    assert tab0.evals[-1][1] == {"cover": "card"}
    assert 0 not in runner._cached and 1 in runner._cached  # unrelated page cache untouched


def test_option_changes_do_not_overwrite_shared_or_swapped_tabs():
    a, b = library.resolve(["neos_cover", "neos_cover?style=platter"])
    for old, new in [([a, a], [a, b]), ([a, b], [b, b]), ([a, b], [b, a])]:
        tabs = {widget: object() for widget in old}
        assert not WidgetRunner._can_update_options_inplace(old, new, tabs, {})


def test_engine_cycle_style_action_cycles_active_host_page(tmp_path):
    engine = Engine(config=tmp_path / "pages.json", fake=True)
    try:
        engine.set_pages(["neos_player", "neos_clock"])
        engine._runner = SimpleNamespace(index=0, _config_at=1.0, _wake=SimpleNamespace(set=lambda: None),
                                         request_stop=lambda: None)
        engine.visible = True

        action = knobmap.Action(knob="screen", gesture="press", kind="cycle_style")
        knobmap.perform(action, None, lambda d: None, engine._cycle_current_style)
        assert engine.pages() == ["neos_player?cover=card", "neos_clock"]

        knobmap.perform(action, None, lambda d: None, engine._cycle_current_style)
        assert engine.pages() == ["neos_player?cover=off", "neos_clock"]

        knobmap.perform(action, None, lambda d: None, engine._cycle_current_style)
        assert engine.pages() == ["neos_player", "neos_clock"]
    finally:
        engine.close()
