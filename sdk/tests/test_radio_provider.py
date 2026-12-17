"""Unit tests for RadioProvider and M3U / URL helpers."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from neos75screen.live.feeds import FeedHub
from neos75screen.live.radio_provider import (
    BUILTIN_STATIONS,
    RadioProvider,
    is_safe_stream_url,
    parse_m3u,
)


class TestRadioProvider(unittest.TestCase):
    def test_url_safety(self) -> None:
        self.assertTrue(is_safe_stream_url("https://ice1.somafm.com/groovesalad-128-mp3"))
        self.assertTrue(is_safe_stream_url("http://ngcdn001.cnr.cn/live/zgzs/index.m3u8"))
        self.assertFalse(is_safe_stream_url("file:///etc/passwd"))
        self.assertFalse(is_safe_stream_url("http://127.0.0.1:47575/api/status"))
        self.assertFalse(is_safe_stream_url("http://localhost/test.mp3"))
        self.assertFalse(is_safe_stream_url("http://169.254.169.254/latest/meta-data"))
        self.assertFalse(is_safe_stream_url("ftp://example.com/stream.mp3"))

    def test_parse_m3u(self) -> None:
        sample = """#EXTM3U
#EXTINF:-1 group-title="新闻",测试新闻台 FM 99.8
https://example.com/news.mp3
#EXTINF:-1,忽略本地回环
http://127.0.0.1:8080/bad.mp3
#EXTINF:-1,爵士电台
https://example.com/jazz.m3u8
"""
        stations = parse_m3u(sample)
        self.assertEqual(len(stations), 2)
        self.assertEqual(stations[0]["name"], "测试新闻台 FM 99.8")
        self.assertEqual(stations[0]["group"], "新闻")
        self.assertEqual(stations[0]["freq"], "99.8")
        self.assertEqual(stations[1]["format"], "hls")

    def test_actions_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events: list[dict] = []
            hub = FeedHub()
            prov = RadioProvider(hub, cache_root=root, on_change=events.append)

            snap = prov.snapshot()
            self.assertFalse(snap["playing"])
            self.assertEqual(len(snap["stations"]), len(BUILTIN_STATIONS))

            res = prov.invoke("toggle")
            self.assertTrue(res["playing"])
            self.assertEqual(res["status"], "buffering")

            res2 = prov.invoke("next")
            self.assertEqual(res2["station"]["id"], BUILTIN_STATIONS[1]["id"])
            self.assertGreater(res2["tune_seq"], 0)

            res3 = prov.invoke("set_volume", {"volume": 42})
            self.assertEqual(res3["volume"], 42)
            self.assertTrue(len(events) >= 3)

            prov.invoke("report_player", {"status": "playing", "program": "晚间音乐会", "signal": 5})
            self.assertEqual(prov.snapshot()["program"], "晚间音乐会")
            self.assertEqual(prov.snapshot()["status"], "playing")

            # Reload from disk preserves selected station & volume
            hub2 = FeedHub()
            prov2 = RadioProvider(hub2, cache_root=root)
            snap2 = prov2.snapshot()
            self.assertEqual(snap2["station"]["id"], BUILTIN_STATIONS[1]["id"])
            self.assertEqual(snap2["volume"], 42)

    def test_keep_playing_toggle(self) -> None:
        hub = FeedHub()
        prov = RadioProvider(hub)
        prov.invoke("play")
        # Default keep_playing=True: leaving radio page keeps audio playing
        prov.set_foreground(True)
        prov.set_foreground(False)
        self.assertTrue(prov.snapshot()["playing"])

        # With keep_playing=False: leaving radio page pauses playback
        prov.configure({"enabled": True, "keep_playing": False, "white_noise": True})
        prov.invoke("play")
        prov.set_foreground(True)
        prov.set_foreground(False)
        self.assertFalse(prov.snapshot()["playing"])

    def test_import_and_reset_stations(self) -> None:
        hub = FeedHub()
        prov = RadioProvider(hub)
        m3u = "#EXTM3U\n#EXTINF:-1,My Custom FM 100.5\nhttps://example.org/custom.mp3\n"
        out = prov.import_m3u(m3u, group="收藏")
        self.assertEqual(out["added"], 1)
        self.assertEqual(out["total"], len(BUILTIN_STATIONS) + 1)

        reset = prov.reset_stations()
        self.assertEqual(len(reset["stations"]), len(BUILTIN_STATIONS))


if __name__ == "__main__":
    unittest.main()


def test_audio_urls_stay_private_and_expire_with_playback():
    from neos75screen.service.radio_stream import RadioStreams, PREFIX
    hub = FeedHub()
    radio = RadioProvider(hub)
    radio.set_stations([{"name": "Test", "url": "https://example.org/live.m3u8?k=private",
                         "fallback_urls": ["https://example.org/private.mp3"]}])
    playing = radio.invoke("play")
    streams = RadioStreams()
    playback = streams.start(radio)
    assert "private" not in repr([playing, playback, hub.get("radio")])
    assert [s["hls"] for s in playback["sources"]] == [True, False]
    key = playback["sources"][0]["url"].removeprefix(PREFIX)
    session, base, _ = streams.resources[key]
    assert radio.is_playing(session)
    body = b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key?private"\nchunk.ts?private\n'
    data = streams._playlist(session, base, body)
    assert b"private" not in data and data.count(PREFIX.encode()) == 2
    radio.invoke("pause")
    assert not radio.is_playing(session)
    radio.invoke("play")
    radio.report_player({"session": session, "status": "error"})
    assert radio.snapshot()["playing"]


def test_radio_rejects_nonpublic_resolution(monkeypatch):
    import pytest
    from neos75screen.live import radio_network as network

    monkeypatch.setattr(network.socket, "getaddrinfo",
                        lambda *a, **kw: [(2, 1, 6, "", ("192.168.1.1", 80))])
    with pytest.raises(ValueError, match="公网"):
        with network.open_public("http://example.org/demo"):
            pytest.fail("unexpected connection")
