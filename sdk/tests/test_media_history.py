"""Tests for the generalized `media_history` capability provider, protocol extensions, HTTP API, and CLI."""
from __future__ import annotations

import base64
import io
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from neos75screen.live import capabilities as caps_mod, feeds as feeds_mod, library
from neos75screen.live.lyrics_provider import LyricsProvider
from neos75screen.live.media_history_provider import (
    MAX_ARTWORK_BYTES,
    STORAGE_FILENAME,
    MediaHistoryProvider,
)
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import cli as ctl
from neos75screen.service.client import ApiFailure, Client
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings, cache_dir
from neos75screen.service.preview import Previewer
from neos75screen.service.server import Service, _handler


def _track(
    title: str,
    *,
    artist: str = "Artist",
    album: str = "Album",
    app: str = "Spotify",
    artwork_id: str = "",
    artwork: str = "",
    artwork_color: str = "",
    has_media: bool = True,
) -> dict:
    return {
        "has_media": has_media,
        "title": title,
        "artist": artist,
        "album": album,
        "app": app,
        "artwork_id": artwork_id,
        "artwork": artwork,
        "artwork_color": artwork_color,
    }


def _wait_until(predicate, timeout: float = 2.5, step: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


# --- Config & metadata ---------------------------------------------------------------------------

def test_media_history_metadata_and_config_validation() -> None:
    hub = feeds_mod.FeedHub()
    provider = MediaHistoryProvider(hub)

    assert isinstance(provider, caps_mod.FeedProvider)
    assert provider.name == "media_history"
    assert provider.title == "播放历史"
    assert provider.topic_prefix == "media_history"
    assert provider.opt_in is False
    assert provider.privacy_sensitive is True
    assert provider.default_config() == {"enabled": True, "max_items": 8, "ttl_hours": 168}
    assert provider.status()["count"] == 0
    assert provider.status()["state"] == "empty"
    assert hub.get("media_history")["state"] == "empty"

    # Boundary values succeed.
    assert provider.validate_config({"enabled": False, "max_items": 1, "ttl_hours": 0}) == {
        "enabled": False, "max_items": 1, "ttl_hours": 0,
    }
    assert provider.validate_config({"enabled": True, "max_items": 16, "ttl_hours": 720}) == {
        "enabled": True, "max_items": 16, "ttl_hours": 720,
    }

    # Invalid configs rejected cleanly (including booleans for int fields).
    for bad in (
        "not-a-dict",
        {"unknown": 1},
        {"enabled": "yes"},
        {"max_items": 0},
        {"max_items": 17},
        {"max_items": True},
        {"max_items": False},
        {"max_items": 4.5},
        {"max_items": "8"},
        {"ttl_hours": -1},
        {"ttl_hours": 721},
        {"ttl_hours": True},
        {"ttl_hours": False},
        {"ttl_hours": 24.5},
        {"ttl_hours": "24"},
    ):
        with pytest.raises(ValueError):
            provider.validate_config(bad)  # type: ignore[arg-type]


# --- Persistence, restart, TTL & max_items -------------------------------------------------------

def test_media_history_disk_persistence_ttl_and_max_items(tmp_path: Path) -> None:
    clock = [1_700_000_000.0]
    hub = feeds_mod.FeedHub()
    provider = MediaHistoryProvider(hub, cache_root=tmp_path, wall=lambda: clock[0])

    # Cap max_items to 3 and record 5 distinct tracks.
    provider.configure({"enabled": True, "max_items": 3, "ttl_hours": 1})
    for idx in range(1, 6):
        clock[0] += 10.0
        provider.on_media_track(_track(
            f"Track {idx}",
            artwork_id=f"art{idx}",
            artwork=f"data:image/jpeg;base64,img{idx}",
            artwork_color=f"#11223{idx}",
        ))

    store_file = tmp_path / STORAGE_FILENAME
    assert store_file.is_file()
    env = hub.get("media_history")
    assert env["state"] == "ready"
    items = env["value"]["items"]
    assert [it["title"] for it in items] == ["Track 5", "Track 4", "Track 3"]
    assert provider.status()["count"] == 3
    assert items[0]["key"] == "spotify|track 5|artist|album"
    assert items[0]["artwork"] == "data:image/jpeg;base64,img5"
    assert items[0]["artwork_color"] == "#112235"

    # Replaying Track 3 moves it to front without creating duplicates.
    clock[0] += 10.0
    provider.on_media_track(_track(
        "Track 3",
        artwork_id="art3",
        artwork="data:image/jpeg;base64,img3",
        artwork_color="#112233",
    ))
    assert [it["title"] for it in hub.get("media_history")["value"]["items"]] == ["Track 3", "Track 5", "Track 4"]

    # Restart with a fresh provider instance loads persisted items and publishes immediately.
    hub2 = feeds_mod.FeedHub()
    provider2 = MediaHistoryProvider(hub2, cache_root=tmp_path, wall=lambda: clock[0])
    assert hub2.get("media_history")["state"] == "ready"
    assert [it["title"] for it in hub2.get("media_history")["value"]["items"]] == ["Track 3", "Track 5", "Track 4"]
    assert provider2.status()["count"] == 3

    # Configure ttl_hours=1 and advance clock past 1 hour -> items expire on refresh/status/restart.
    provider2.configure({"enabled": True, "max_items": 3, "ttl_hours": 1})
    clock[0] += 3601.0
    provider2.refresh()
    assert hub2.get("media_history")["state"] == "empty"
    assert hub2.get("media_history")["value"] is None
    assert provider2.status()["count"] == 0
    assert not store_file.exists()


def test_media_history_ttl_zero_permanent_across_restart(tmp_path: Path) -> None:
    clock = [1_700_000_000.0]
    hub1 = feeds_mod.FeedHub()
    p1 = MediaHistoryProvider(hub1, cache_root=tmp_path, wall=lambda: clock[0])
    p1.configure({"enabled": True, "max_items": 10, "ttl_hours": 0})
    for idx in range(1, 11):
        clock[0] += 1.0
        p1.on_media_track(_track(f"Perm {idx}", artwork_id=f"p{idx}", artwork=f"data:image/jpeg;base64,p{idx}"))
    assert p1.status()["count"] == 10

    # Advance 10 years!
    clock[0] += 10 * 365 * 86400.0

    # Simulate Engine startup: __init__ runs with default config (168h / 8 items),
    # then ProviderManager.configure_all applies saved config (ttl_hours=0, max_items=10).
    hub2 = feeds_mod.FeedHub()
    p2 = MediaHistoryProvider(hub2, cache_root=tmp_path, wall=lambda: clock[0])
    p2.configure({"enabled": True, "max_items": 10, "ttl_hours": 0})
    assert hub2.get("media_history")["state"] == "ready"
    assert p2.status()["count"] == 10
    assert [it["title"] for it in hub2.get("media_history")["value"]["items"]][:3] == ["Perm 10", "Perm 9", "Perm 8"]


def test_media_history_corrupt_disk_file_handled_gracefully(tmp_path: Path) -> None:
    (tmp_path / STORAGE_FILENAME).write_text("{corrupt json", encoding="utf-8")
    hub = feeds_mod.FeedHub()
    provider = MediaHistoryProvider(hub, cache_root=tmp_path)
    assert provider.status()["count"] == 0
    assert hub.get("media_history")["state"] == "empty"


# --- Deduplication, artwork upgrades, size caps & has_media=False --------------------------------

def test_media_history_dedup_artwork_upgrade_preservation_and_caps(tmp_path: Path) -> None:
    clock = [1_700_000_000.0]
    hub = feeds_mod.FeedHub()
    provider = MediaHistoryProvider(hub, cache_root=tmp_path, wall=lambda: clock[0])

    # Empty title and empty artwork_id is ignored.
    provider.on_media_track(_track("", artist="", album="", app="", artwork_id="", artwork=""))
    assert provider.status()["count"] == 0

    # 1. Track arrives before artwork.
    provider.on_media_track(_track("Aerial", artist="Low Tide", album="Coast", app="Spotify"))
    assert provider.status()["count"] == 1
    assert hub.get("media_history")["value"]["items"][0]["artwork"] == ""

    # 2. Low-res cover arrives -> upgrades in place, no duplicate.
    clock[0] += 1.0
    provider.on_media_track(_track(
        "Aerial", artist="Low Tide", album="Coast", app="Spotify",
        artwork_id="low1", artwork="data:image/jpeg;base64,lowres", artwork_color="#445566",
    ))
    assert provider.status()["count"] == 1
    item = hub.get("media_history")["value"]["items"][0]
    assert item["artwork_id"] == "low1" and item["artwork"] == "data:image/jpeg;base64,lowres"

    # 3. Sharper cover arrives -> upgrades artwork, artwork_id, artwork_color without duplicate!
    clock[0] += 1.0
    provider.on_media_track(_track(
        "Aerial", artist="Low Tide", album="Coast", app="Spotify",
        artwork_id="hi1", artwork="data:image/jpeg;base64,highres", artwork_color="#778899",
    ))
    assert provider.status()["count"] == 1
    item = hub.get("media_history")["value"]["items"][0]
    assert item["artwork_id"] == "hi1"
    assert item["artwork"] == "data:image/jpeg;base64,highres"
    assert item["artwork_color"] == "#778899"

    # 4. Transient update lacking artwork preserves existing artwork metadata.
    clock[0] += 1.0
    provider.on_media_track(_track("Aerial", artist="Low Tide", album="Coast", app="Spotify"))
    assert provider.status()["count"] == 1
    item = hub.get("media_history")["value"]["items"][0]
    assert item["artwork_id"] == "hi1"
    assert item["artwork"] == "data:image/jpeg;base64,highres"
    assert item["artwork_color"] == "#778899"

    # 5. Artwork-first update (empty title, non-empty artwork_id) merges cleanly when title settles.
    clock[0] += 1.0
    provider.on_media_track(_track(
        "", artist="", album="", app="Spotify",
        artwork_id="pending_art", artwork="data:image/jpeg;base64,pending", artwork_color="#123456",
    ))
    assert provider.status()["count"] == 2
    clock[0] += 1.0
    provider.on_media_track(_track(
        "Late Title", artist="Band", album="LP", app="Spotify",
        artwork_id="pending_art", artwork="data:image/jpeg;base64,pending", artwork_color="#123456",
    ))
    assert provider.status()["count"] == 2
    assert hub.get("media_history")["value"]["items"][0]["title"] == "Late Title"

    # 6. Different track on the SAME album sharing artwork_id stays a distinct entry.
    clock[0] += 1.0
    provider.on_media_track(_track(
        "Second Song", artist="Band", album="LP", app="Spotify",
        artwork_id="pending_art", artwork="data:image/jpeg;base64,pending", artwork_color="#123456",
    ))
    assert provider.status()["count"] == 3
    assert [it["title"] for it in hub.get("media_history")["value"]["items"][:2]] == ["Second Song", "Late Title"]

    # 7. Bogus huge artwork string (> 128 KiB) and non-data URLs are rejected cleanly.
    bogus_huge = "data:image/jpeg;base64," + ("A" * (MAX_ARTWORK_BYTES + 1024))
    provider.on_media_track(_track("Huge Bogus", artwork_id="bogus", artwork=bogus_huge))
    assert hub.get("media_history")["value"]["items"][0]["artwork"] == ""

    provider.on_media_track(_track("Evil URL", artwork_id="evil", artwork="https://example.com/cover.jpg"))
    assert hub.get("media_history")["value"]["items"][0]["artwork"] == ""

    # 8. Real valid high-entropy raster image > 128 KiB is downscaled into a compact <= 128 KiB JPEG thumbnail.
    noisy = Image.frombytes("RGB", (480, 480), os.urandom(480 * 480 * 3))
    raw_png = io.BytesIO()
    noisy.save(raw_png, format="PNG")
    big_valid_url = "data:image/png;base64," + base64.b64encode(raw_png.getvalue()).decode("ascii")
    assert len(big_valid_url.encode("utf-8")) > MAX_ARTWORK_BYTES
    provider.on_media_track(_track("Noisy Cover", artwork_id="noisy", artwork=big_valid_url))
    stored_art = hub.get("media_history")["value"]["items"][0]["artwork"]
    assert stored_art.startswith("data:image/jpeg;base64,")
    assert len(stored_art.encode("utf-8")) <= MAX_ARTWORK_BYTES

    # 9. Player stopping (has_media=False or None) NEVER clears history!
    count_before = provider.status()["count"]
    provider.on_media_track(_track("", has_media=False))
    provider.on_media_track(None)
    assert provider.status()["count"] == count_before
    assert hub.get("media_history")["state"] == "ready"
    assert (tmp_path / STORAGE_FILENAME).is_file()


def test_history_keeps_sharpest_matching_cover_across_tracks_and_restart(tmp_path):
    def cover(side, reverse=False):
        img = Image.new("RGB", (side, side), "#19343a")
        x = side // 2 if reverse else 0
        img.paste("#fa8f43", (x, 0, x + side // 2, side))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=87)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

    hub = feeds_mod.FeedHub()
    low, high = cover(100), cover(480)
    first = _track("A", artwork_id="thumb", artwork=low, album="")
    second = _track("B", artwork_id="hd", artwork=high, artwork_color="#112233")
    # Old installations may already have both sizes under different track names.
    (tmp_path / STORAGE_FILENAME).write_text(json.dumps({"v": 1, "items": [
        dict(first, played_at=time.time()), dict(second, played_at=time.time()),
    ]}), encoding="utf-8")
    history = MediaHistoryProvider(hub, cache_root=tmp_path)
    restored = hub.get("media_history")["value"]["items"]
    assert len(restored) == 2 and all(item["artwork"] == high for item in restored)
    history.clear()
    history.on_media_track(first)
    history.on_media_track({**second, "title": "A"})  # album and HD arrive together
    history.on_media_track(first)
    items = hub.get("media_history")["value"]["items"]
    assert len(items) == 1 and items[0]["artwork"] == high
    assert items[0]["artwork_id"] == "hd" and items[0]["artwork_color"] == "#112233"
    assert items[0]["source_artwork_id"] == "thumb"
    assert items[0]["cover_id"] == "thumb"

    history.on_media_track(second)
    history = MediaHistoryProvider(hub, cache_root=tmp_path)
    history.on_media_track(first)
    items = hub.get("media_history")["value"]["items"]
    assert [it["title"] for it in items] == ["A", "B"]
    assert all(it["artwork"] == high and it["artwork_id"] == "hd" for it in items)
    assert items[0]["cover_id"] == items[1]["cover_id"]

    # A genuinely different, smaller replacement must win even with the same palette.
    history.on_media_track(_track("A", artwork_id="fix", artwork=cover(100, True)))
    items = hub.get("media_history")["value"]["items"]
    assert [it["artwork_id"] for it in items] == ["fix", "hd"]
    assert items[0]["cover_id"] != items[1]["cover_id"]


# --- Unsubscribed recording, disable/enable & clear() --------------------------------------------

def test_media_history_cycle_scoped_recording_disable_and_clear(tmp_path: Path) -> None:
    hub = feeds_mod.FeedHub()
    mgr = caps_mod.ProviderManager(hub, cache_root=tmp_path, cycle_scoped=True)
    provider = mgr.register(MediaHistoryProvider(hub, cache_root=tmp_path))

    # Removed from knob cycle (not in cycle_topics): tracks are ignored with zero disk writes.
    mgr.sync_cycle_topics(set())
    mgr.sync_demand(set())
    mgr.on_media_track(_track("Offline Track", artwork_id="a0", artwork="data:image/jpeg;base64,offline"))
    assert provider.status()["count"] == 0
    assert provider.status()["in_cycle"] is False
    assert provider.status()["state"] == "idle"
    assert not (tmp_path / STORAGE_FILENAME).exists()

    # Added to knob cycle (e.g. neos_cover in pages.json, even while user views another page): records immediately.
    mgr.sync_cycle_topics({"media_history"})
    assert provider.status()["in_cycle"] is True
    assert provider.status()["count"] == 1  # replayed last active track on re-entry!
    mgr.on_media_track(_track("In-Cycle Track", artwork_id="a1", artwork="data:image/jpeg;base64,in_cycle"))
    assert provider.status()["count"] == 2
    assert provider.status()["state"] == "ready"
    assert hub.get("media_history")["state"] == "ready"
    assert (tmp_path / STORAGE_FILENAME).is_file()

    # Removing from knob cycle again immediately stops background recording (keeps existing cache intact).
    mgr.sync_cycle_topics(set())
    mgr.on_media_track(_track("Ignored After Removal", artwork_id="a_rem", artwork="data:image/jpeg;base64,rem"))
    assert provider.status()["count"] == 2
    assert provider.status()["state"] == "idle"

    # Re-add to cycle, then test disabling stops recording without destroying cached count.
    mgr.sync_cycle_topics({"media_history"})
    st_off = mgr.update_config("media_history", {"enabled": False})
    assert st_off["enabled"] is False
    assert st_off["state"] == "disabled"
    assert st_off["count"] == 3  # includes track replayed on re-entry before disable
    assert hub.get("media_history")["state"] == "disabled"
    assert hub.get("media_history")["value"] is None

    mgr.on_media_track(_track("Ignored While Off", artwork_id="a2", artwork="data:image/jpeg;base64,ignored"))
    assert provider.status()["count"] == 3
    mgr.on_media_track(None)  # playback stopped while disabled

    # Re-enabling restores previously cached items immediately without backfilling tracks played while disabled.
    st_on = mgr.update_config("media_history", {"enabled": True})
    assert st_on["enabled"] is True
    assert st_on["state"] == "ready"
    assert st_on["count"] == 3
    assert hub.get("media_history")["state"] == "ready"

    # clear() removes items + disk file and publishes state="empty".
    st_clr = mgr.clear("media_history")
    assert st_clr["count"] == 0
    assert st_clr["state"] == "empty"
    assert hub.get("media_history")["state"] == "empty"
    assert hub.get("media_history")["value"] is None
    assert not (tmp_path / STORAGE_FILENAME).exists()

    # clear() while disabled still deletes disk file and keeps state="disabled".
    mgr.on_media_track(_track("Temp Track", artwork_id="a3", artwork="data:image/jpeg;base64,temp"))
    assert (tmp_path / STORAGE_FILENAME).is_file()
    mgr.update_config("media_history", {"enabled": False})
    st_clr_off = mgr.clear("media_history")
    assert st_clr_off["count"] == 0
    assert st_clr_off["state"] == "disabled"
    assert hub.get("media_history")["state"] == "disabled"
    assert not (tmp_path / STORAGE_FILENAME).exists()

    with pytest.raises(KeyError):
        mgr.clear("unknown_capability")


# --- WidgetRunner._notify_media_change & LyricsProvider coexistence ------------------------------

def test_runner_notify_media_change_artwork_upgrade_and_lyrics_dedup(tmp_path: Path) -> None:
    hub = feeds_mod.FeedHub()
    mgr = caps_mod.ProviderManager(hub, cache_root=tmp_path)
    history = mgr.register(MediaHistoryProvider(hub, cache_root=tmp_path))

    lyrics_calls: list[tuple[str, str]] = []

    def fake_lyrics(title: str, artist: str):
        lyrics_calls.append((title, artist))
        return (f"[00:01.00]{title} line", None)

    lyrics = mgr.register(LyricsProvider(hub, online_fetcher=fake_lyrics))
    mgr.sync_demand({"lyrics", "media_history"})

    received: list[dict | None] = []

    def on_media(payload: dict | None) -> None:
        received.append(payload)
        mgr.on_media_track(payload)

    w_clock = library.resolve(["neos_clock"])[0]
    runner = WidgetRunner(
        [w_clock],
        out_dir=tmp_path / "out",
        feeds=hub,
        on_media_change=on_media,
        log=lambda *_: None,
    )

    try:
        # 1. Track starts without artwork yet.
        runner._notify_media_change({
            "has_media": True, "title": "Blue Hour", "artist": "Mika", "album": "Dawn", "app": "Spotify",
            "artwork_id": "", "artwork": "", "artwork_color": "",
        })
        assert _wait_until(lambda: hub.get("lyrics")["state"] == "ready")
        assert len(received) == 1
        assert received[-1]["artwork_id"] == ""
        assert lyrics_calls == [("Blue Hour", "Mika")]
        assert history.status()["count"] == 1

        # 2. Identical frame is deduplicated.
        runner._notify_media_change({
            "has_media": True, "title": "Blue Hour", "artist": "Mika", "album": "Dawn", "app": "Spotify",
            "artwork_id": "", "artwork": "", "artwork_color": "",
        })
        assert len(received) == 1

        # 3. Sharper/async artwork arrives for the same track -> delivered to MediaHistoryProvider, NOT refetched by LyricsProvider!
        runner._notify_media_change({
            "has_media": True, "title": "Blue Hour", "artist": "Mika", "album": "Dawn", "app": "Spotify",
            "artwork_id": "sharp99", "artwork": "data:image/jpeg;base64,sharpimg", "artwork_color": "#336699",
        })
        assert len(received) == 2
        assert received[-1]["artwork_id"] == "sharp99"
        assert received[-1]["artwork"] == "data:image/jpeg;base64,sharpimg"
        assert received[-1]["artwork_color"] == "#336699"

        assert history.status()["count"] == 1
        item = hub.get("media_history")["value"]["items"][0]
        assert item["artwork_id"] == "sharp99"
        assert item["artwork"] == "data:image/jpeg;base64,sharpimg"
        assert item["artwork_color"] == "#336699"

        # LyricsProvider must NOT have cleared or re-fetched lyrics on artwork_id-only update.
        assert lyrics_calls == [("Blue Hour", "Mika")]
        assert hub.get("lyrics")["state"] == "ready"
        assert hub.get("lyrics")["value"]["title"] == "Blue Hour"

        # 4. Media stops -> emits None; lyrics clear, history stays intact.
        runner._notify_media_change({"has_media": False})
        assert received[-1] is None
        assert hub.get("lyrics")["state"] == "empty"
        assert hub.get("media_history")["state"] == "ready"
        assert history.status()["count"] == 1
    finally:
        mgr.close()


# --- FeedPolicy, RESERVED_TOPICS & Previewer privacy stripping -----------------------------------

def test_media_history_topic_policy_and_previewer_stripping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))

    assert "media_history" in feeds_mod.PROVIDER_TOPICS
    assert "media_history" in feeds_mod.BUILTIN_TOPICS
    assert "media_history" in feeds_mod.RESERVED_TOPICS
    assert "media_history" not in feeds_mod.PUBLIC_TOPICS
    assert feeds_mod.parse_feed_specs("media_history") == {"media_history": "media_history"}

    hub = feeds_mod.FeedHub()
    with pytest.raises(feeds_mod.FeedForbidden):
        hub.push_external("media_history", {"items": []})
    with pytest.raises(feeds_mod.FeedForbidden):
        hub.clear_external("media_history")

    w_builtin = library.resolve(["neos_clock"])[0]
    custom_file = custom_dir / "my_history.html"
    custom_file.write_text('<body data-feeds="media_history"></body>', encoding="utf-8")
    w_custom = library.Widget(custom_file.resolve())

    policy = feeds_mod.FeedPolicy()
    assert policy.is_authorized(w_builtin, "media_history") is True
    assert policy.is_authorized(w_custom, "media_history") is False

    policy.set_grants({"custom:my_history": ["media_history"]})
    assert policy.is_authorized(w_custom, "media_history") is True

    # Previewer wired into Engine automatically strips privacy-sensitive `media_history`.
    previewer = Previewer(tmp_path / "preview_cache", log=lambda *_: None)
    engine = Engine(
        Settings(run_on_start=False),
        fake=True,
        config=tmp_path / "pages.json",
        settings_path=tmp_path / "settings.json",
        previewer=previewer,
        log_stdout=False,
    )
    try:
        assert "media_history" in engine.capabilities.privacy_sensitive_topics()
        dirty = {
            "kb_battery": 88,
            "feeds": {
                "media_history": {
                    "v": 1, "rev": 1, "state": "ready",
                    "value": {"items": [{"title": "SECRET_SONG", "artwork": "data:image/jpeg;base64,secret"}]},
                },
                "weather": {"v": 1, "rev": 1, "state": "ready", "value": {"city": "香港", "temp": 22}},
            },
        }
        cleaned = previewer._safe_data(dirty)
        assert cleaned is not None
        assert set(cleaned["feeds"]) == {"weather"}
        assert "SECRET_SONG" not in json.dumps(cleaned, ensure_ascii=False)

        only_hist = {
            "kb_battery": None,
            "feeds": {"media_history": {"v": 1, "rev": 1, "state": "ready", "value": {"items": [{"title": "SECRET"}]}}},
        }
        assert previewer._key(w_builtin, "Page 7", {"kb_battery": None}) == previewer._key(w_builtin, "Page 7", only_hist)
    finally:
        engine.close()


# --- HTTP POST /api/capabilities/{name}/clear, SSE & CLI -----------------------------------------

def test_http_clear_endpoint_sse_and_cli_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    invalidated: list[str] = []
    fake_previewer = SimpleNamespace(
        dirs=[],
        invalidate=lambda: invalidated.append("preview"),
        set_sensitive_topics=lambda _t: None,
        close=lambda: None,
    )
    engine = Engine(
        Settings(run_on_start=False),
        fake=True,
        config=tmp_path / "pages.json",
        settings_path=tmp_path / "settings.json",
        previewer=fake_previewer,
        log_stdout=False,
    )
    woken: list[str] = []
    fake_runner = SimpleNamespace(
        invalidate_feeds=lambda: invalidated.append("runner"),
        wake_for_feed=lambda topic: woken.append(topic),
    )
    engine._runner = fake_runner  # type: ignore[assignment]

    svc = Service(engine, port=0, discovery=tmp_path / "service.json", poll_interval=0.01)
    thread = svc.start_background()
    try:
        deadline = time.monotonic() + 5
        api = None
        while time.monotonic() < deadline:
            if (tmp_path / "service.json").exists():
                try:
                    api = Client.discover(tmp_path / "service.json", timeout=2)
                    break
                except Exception:
                    pass
            time.sleep(0.02)
        assert api is not None

        # MediaHistoryProvider is registered out of the box.
        caps = {c["name"]: c for c in api.get("/api/capabilities")["capabilities"]}
        assert "media_history" in caps
        assert caps["media_history"]["enabled"] is True
        assert caps["media_history"]["privacy_sensitive"] is True
        assert caps["media_history"]["count"] == 0
        assert caps["media_history"]["config"] == {"enabled": True, "max_items": 8, "ttl_hours": 168}

        # Record a track and verify count + disk persistence.
        engine.capabilities.on_media_track(_track(
            "Midnight Express", artwork_id="m1", artwork="data:image/jpeg;base64,mid", artwork_color="#223344",
        ))
        store_file = cache_dir() / STORAGE_FILENAME
        assert store_file.is_file()
        caps_after = {c["name"]: c for c in api.get("/api/capabilities")["capabilities"]}
        assert caps_after["media_history"]["count"] == 1
        assert caps_after["media_history"]["state"] == "ready"

        # Query-string ?token= must be rejected (header-only auth on /api/capabilities/{name}/clear).
        cls = _handler(svc)
        h = cls.__new__(cls)
        h.path = f"/api/capabilities/media_history/clear?token={svc.token}"
        h.headers = {"Host": "localhost", "Content-Length": "0"}
        h.rfile, h._json = io.BytesIO(b""), Mock()
        h._dispatch("POST")
        assert h._json.call_args.args[0] == 401

        # 404 on unknown capability.
        with pytest.raises(ApiFailure) as err_404:
            api.post("/api/capabilities/no_such_cap/clear")
        assert err_404.value.status == 404

        # POST /api/capabilities/media_history/clear invalidates runner & previewer, deletes file, emits SSE.
        invalidated.clear()
        woken.clear()
        sub = engine.bus.subscribe()
        try:
            cleared = api.post("/api/capabilities/media_history/clear")
            assert cleared["name"] == "media_history"
            assert cleared["count"] == 0
            assert cleared["state"] == "empty"
            assert not store_file.exists()
            assert "runner" in invalidated and "preview" in invalidated
            assert "media_history" in woken

            cap_events = []
            while not sub.empty():
                ev = sub.get_nowait()
                if ev.get("type") == "capability":
                    cap_events.append(ev)
            assert cap_events and cap_events[-1]["name"] == "media_history"
            assert cap_events[-1]["capability"]["count"] == 0
        finally:
            engine.bus.unsubscribe(sub)

        # CLI `neos75ctl capability clear media_history` (JSON and human text modes).
        engine.capabilities.on_media_track(_track(
            "CLI Song", artwork_id="c1", artwork="data:image/jpeg;base64,cli",
        ))
        assert store_file.is_file()
        assert ctl.main(["capability", "clear", "media_history", "--json"]) == 0
        cli_json = json.loads(capsys.readouterr().out)
        assert cli_json["name"] == "media_history" and cli_json["count"] == 0 and cli_json["state"] == "empty"
        assert not store_file.exists()

        engine.capabilities.on_media_track(_track(
            "CLI Song 2", artwork_id="c2", artwork="data:image/jpeg;base64,cli2",
        ))
        assert ctl.main(["capability", "clear", "media_history"]) == 0
        text_out = capsys.readouterr().out
        assert "media_history" in text_out
        assert not store_file.exists()

        # Unknown capability returns error exit code cleanly.
        assert ctl.main(["capability", "clear", "unknown_cap", "--json"]) != 0
        err_json = json.loads(capsys.readouterr().out)
        assert err_json["status"] == 404
    finally:
        engine._runner = None
        svc.shutdown()
        thread.join(15)
