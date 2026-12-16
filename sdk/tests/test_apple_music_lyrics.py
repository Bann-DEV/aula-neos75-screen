"""Offline Apple Music playback, local TTML and lyrics source selection."""
from __future__ import annotations

import json
import sqlite3
import threading
import urllib.parse
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from neos75screen.live import library, lyrics_provider as lyrics
from neos75screen.live.feeds import FeedHub
from neos75screen.live.runner import WidgetRunner
from neos75screen.live.ttml import parse_ttml

TTML = """<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttm="http://www.w3.org/ns/ttml#metadata"
              xmlns:itunes="http://music.apple.com/lyric-ttml-internal">
  <head><metadata><translations><translation xml:lang="zh-Hans">
    <text for="L1">海风</text>
  </translation></translations></metadata></head>
  <body><div>
    <p begin="00:00:09.250" end="00:00:12"><span>晚</span><span>霞</span>
      <span ttm:role="x-translation">Sunset</span><span ttm:role="x-roman">wan xia</span></p>
    <p itunes:key="L1"><span begin="0:04.50">Sea</span> <span begin="5.1s">breeze</span></p>
    <p>untimed</p>
  </div></body>
</tt>"""
LINES = [{"t": 4.5, "text": "Sea breeze", "trans": "海风"}, {"t": 9.25, "text": "晚霞", "trans": "Sunset"}]
TRACK = {"has_media": True, "app": "音乐", "source": "com.apple.Music", "title": "Tide",
         "artist": "Wave", "album": "Ocean", "dur": 180.2}


def _finish(provider):
    with provider._lock:
        threads = list(provider._threads)
    for worker in threads:
        worker.join(2)
        assert not worker.is_alive()


def test_local_ttml_and_lrc_priority(tmp_path):
    assert parse_ttml(TTML) == LINES
    assert not parse_ttml('<!DOCTYPE tt [<!ENTITY a "x">]><tt><body><p begin="1s">&a;</p></body></tt>')
    assert not parse_ttml('<tt><body><p begin="bad">untimed</p></body></tt>')
    (tmp_path / "Wave - Tide.ttml").write_text(TTML, encoding="utf-8")
    (tmp_path / "Wave - Tide.lrc").write_text("[00:01.00]First", encoding="utf-8")
    assert lyrics.load_local_lrc(str(tmp_path), "Tide", "Wave")[0]["text"] == "First"
    (tmp_path / "Wave - Tide.lrc").write_text("untimed", encoding="utf-8")
    assert lyrics.load_local_lrc(str(tmp_path), "Tide", "Wave") == LINES
    (tmp_path / "Wave - Tide.ttml").write_bytes(b"x" * (lyrics.MAX_LRC_BYTES + 1))
    assert lyrics.load_local_lrc(str(tmp_path), "Tide", "Wave") is None


@pytest.mark.parametrize("on_disk", [True, False])
def test_mac_music_cache_match_and_refresh(tmp_path, monkeypatch, on_disk):
    monkeypatch.setattr(lyrics, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    cache = tmp_path / "Library/Caches/com.apple.Music"
    (cache / "fsCachedData").mkdir(parents=True)
    attrs = {"name": "Tide", "artistName": "Wave", "albumName": "Ocean", "durationInMillis": 180200}
    record = {"attributes": {"ttmlLocalizations": {"zh-Hans": TTML}}}
    song = {"attributes": attrs, "relationships": {"syllable-lyrics": {"data": [record]}}}
    raw = json.dumps({"data": [song]}).encode()
    if on_disk:
        (cache / "fsCachedData" / "AB-52").write_bytes(raw)
        raw = b"AB-52"
    with closing(sqlite3.connect(cache / "Cache.db")) as db:
        db.executescript("""
            CREATE TABLE cfurl_cache_response(entry_ID, request_key, time_stamp);
            CREATE TABLE cfurl_cache_receiver_data(entry_ID, isDataOnFS, receiver_data);
            INSERT INTO cfurl_cache_response VALUES (1, 'songs?include=syllable-lyrics', 1),
                                                    (2, 'syllable-lyrics', 2), (3, 'syllable-lyrics', 3);
            INSERT INTO cfurl_cache_receiver_data VALUES (2, 1, '../other'), (3, 0, 'malformed');
        """)
        db.execute("INSERT INTO cfurl_cache_receiver_data VALUES (1, ?, ?)", (on_disk, raw))
        db.commit()

    calls = []
    hub = FeedHub()
    with closing(lyrics.LyricsProvider(hub, online_fetcher=lambda *args: calls.append(args))) as provider:
        provider.configure({"online": False, "lyrics_dir": str(tmp_path)})
        provider.sync_subscriptions({"lyrics"})
        provider.on_media_track(TRACK)
        _finish(provider)
        assert hub.get("lyrics")["value"]["lines"] == LINES
        for change in ({"dur": 195}, {"album": "Live"}, {"artist": "Other"}, {"source": "com.spotify.client"}):
            provider.on_media_track({**TRACK, **change})
            _finish(provider)
            assert hub.get("lyrics")["state"] == "empty"
        provider.on_media_track(TRACK)
        (tmp_path / "Tide.lrc").write_text("[00:02]Override", encoding="utf-8")
        provider.refresh()
        _finish(provider)
        assert hub.get("lyrics")["value"]["lines"][0]["text"] == "Override"
        assert calls == []


@pytest.mark.parametrize("app,source", [("AppleInc.AppleMusic_winabc!App", "smtc"),
                                         ("Apple Music", "com.apple.Music"), ("音乐", "com.apple.Music")])
def test_apple_music_lyrics_runner(tmp_path, monkeypatch, app, source):
    calls = []
    monkeypatch.setattr(lyrics, "cached_ttml", lambda *_: ())

    def get(url, **kwargs):
        calls.append(url)
        if "music.163.com" in url:
            # Reject this same-name recording with a different duration.
            return {"result": {"songs": [{"id": 12, "name": "Tide", "artists": [{"name": "Wave"}],
                                          "duration": 225000}]}}
        return {"trackName": "Tide", "artistName": "Wave", "duration": 181, "syncedLyrics": "[00:03]Matched"}

    monkeypatch.setattr(lyrics, "_http_get_json", get)
    hub = FeedHub()
    with closing(lyrics.LyricsProvider(hub)) as provider:
        provider.sync_subscriptions({"lyrics"})
        runner = WidgetRunner(library.resolve(["neos_lyrics"]), out_dir=tmp_path, on_media_change=provider.on_media_track)
        track = {**TRACK, "app": app, "source": source}
        runner._notify_media_change(track)
        _finish(provider)
        assert hub.get("lyrics")["value"] == {"title": "Tide", "artist": "Wave",
                                              "lines": [{"t": 3, "text": "Matched", "trans": ""}]}
        assert calls[1].startswith("https://lrclib.net/api/get?")
        assert urllib.parse.parse_qs(urllib.parse.urlsplit(calls[1]).query) == {
            "track_name": ["Tide"], "artist_name": ["Wave"], "album_name": ["Ocean"], "duration": ["180"]}
        runner._notify_media_change({**track, "pos": 35, "dur": 180.1, "artwork_id": "updated"})
        _finish(provider)
        assert len(calls) == 2
        runner._notify_media_change({**track, "dur": 204})
        _finish(provider)
        assert len(calls) == 4
        assert hub.get("lyrics")["state"] == "empty"


def test_online_fallback_timeout_retries_and_keeps_other_apps_unchanged(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        raise TimeoutError("offline")

    monkeypatch.setattr(lyrics, "_http_get_json", get)
    monkeypatch.setattr(lyrics, "cached_ttml", lambda *_: ())
    hub = FeedHub()
    with closing(lyrics.LyricsProvider(hub)) as provider:
        provider.sync_subscriptions({"lyrics"})
        for track in (TRACK, {**TRACK, "source": "other", "app": "Other"}, TRACK):
            provider.on_media_track(track)
            _finish(provider)
            assert hub.get("lyrics")["state"] == "empty"
        assert [urllib.parse.urlsplit(url).hostname for url in calls] == [
            "music.163.com", "lrclib.net", "music.163.com", "music.163.com", "lrclib.net"]


@pytest.mark.parametrize("stop", ["disable_online", "change_track"])
def test_stale_lookup_cannot_start_fallback(monkeypatch, stop):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        entered.set()
        release.wait(2)
        return None

    monkeypatch.setattr(lyrics, "_http_get_json", get)
    monkeypatch.setattr(lyrics, "cached_ttml", lambda *_: ())
    hub = FeedHub()
    with closing(lyrics.LyricsProvider(hub)) as provider:
        provider.sync_subscriptions({"lyrics"})
        provider.on_media_track(TRACK)
        assert entered.wait(2)
        if stop == "disable_online":
            provider.configure({"online": False})
        else:
            provider.on_media_track(None)
        release.set()
        _finish(provider)
        assert len(calls) == 1
        assert hub.get("lyrics")["state"] == "empty"
