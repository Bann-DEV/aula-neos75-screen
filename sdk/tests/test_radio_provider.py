"""Unit tests for RadioProvider and M3U / URL helpers."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import pytest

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
    updated = streams._playlist(session, base, body + b"chunk2.ts\n")
    assert updated.startswith(data)
    assert len(streams.resources) == 5  # two sources, key, two distinct segments
    radio.invoke("pause")
    assert not radio.is_playing(session)
    radio.invoke("play")
    assert streams.start(radio)["sources"][0]["url"] != PREFIX + key
    assert key not in streams.resources
    radio.report_player({"session": session, "status": "error"})
    assert radio.snapshot()["playing"]


def test_radio_rejects_nonpublic_resolution(monkeypatch):
    from neos75screen.live import radio_network as network

    monkeypatch.setattr(network.socket, "getaddrinfo",
                        lambda *a, **kw: [(2, 1, 6, "", ("192.168.1.1", 80))])
    with pytest.raises(ValueError, match="公网"):
        with network.open_public("http://example.org/demo"):
            pytest.fail("unexpected connection")


@pytest.mark.parametrize("url, addresses", [
    ("https://example.org/", ["198.18.0.1"]),
    ("https://ngcdn001.cnr.cn.example.org/", ["198.19.1.1"]),
    ("http://ngcdn001.cnr.cn/", ["198.18.0.1"]),
    ("https://ngcdn001.cnr.cn:8443/", ["198.18.0.1"]),
    ("https://ngcdn001.cnr.cn/", ["198.18.0.1", "10.0.0.1"]),
    ("https://ngcdn001.cnr.cn/", ["127.0.0.1"]),
    ("https://ngcdn001.cnr.cn/", ["::ffff:192.168.0.1"]),
])
def test_proxy_exception_never_covers_custom_or_private_addresses(monkeypatch, url, addresses):
    from neos75screen.live import radio_network as net
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", (ip, 443)) for ip in addresses])
    monkeypatch.setattr(net, "_system_proxy", lambda host: pytest.fail("proxy contacted"))
    monkeypatch.setattr(net.socket, "socket", lambda *a: pytest.fail("socket opened"))
    with pytest.raises(ValueError):
        net._Connection(urlsplit(url), 1).connect()


def test_fake_ip_system_proxy_and_tun(monkeypatch):
    from unittest.mock import Mock
    from neos75screen.live import radio_network as net
    addr = ("198.18.8.20", 443)
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", addr)])
    proxy = Mock()
    monkeypatch.setattr(net.http.client, "HTTPSConnection", proxy)
    monkeypatch.setattr(net.urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:7890"})
    monkeypatch.setattr(net.urllib.request, "proxy_bypass", lambda host: False)
    url = urlsplit(BUILTIN_STATIONS[0]["url"])
    conn = net._Connection(url, 3)
    conn.connect()
    proxy.assert_called_once_with("127.0.0.1", 7890, timeout=3)
    proxy.return_value.set_tunnel.assert_called_once_with(url.hostname, 443)
    conn.close()
    monkeypatch.setattr(net.urllib.request, "getproxies", lambda: {})
    sock, ctx = Mock(), Mock()
    monkeypatch.setattr(net.socket, "socket", lambda *args: sock)
    monkeypatch.setattr(net.ssl, "create_default_context", lambda: ctx)
    net._Connection(url, 3).connect()
    sock.connect.assert_called_once_with(addr)
    ctx.wrap_socket.assert_called_once_with(sock, server_hostname=url.hostname)
    for station in BUILTIN_STATIONS:
        for source in [station["url"], *station["fallback_urls"]]:
            assert urlsplit(source).hostname in net._PROXY_HOSTS and source.startswith("https://")


def test_upgrade_catalog_only_replaces_unedited_builtin_sources(tmp_path):
    from neos75screen.live.radio_provider import _V1_SOURCES
    old = [{"id": key, "url": url, "fallback_urls": backups, "builtin": True, "name": "自选"}
           for key, (url, backups) in _V1_SOURCES.items()]
    old[0]["url"] = "https://example.org/mine"
    old[1]["fallback_urls"] = ["https://example.org/other"]
    old[2]["builtin"] = False
    (tmp_path / "radio_state.json").write_text(json.dumps({"v": 1, "station_id": "cnr2", "stations": old}))
    prov = RadioProvider(FeedHub(), cache_root=tmp_path)
    assert prov.snapshot()["station"]["id"] == "cnr2"
    assert [s["id"] for s in prov.snapshot()["stations"]] == [s["id"] for s in old]
    for i, st in enumerate(old):
        saved = prov.get_station_by_id(st["id"])
        target = st if i < 3 else next(b for b in BUILTIN_STATIONS if b["id"] == st["id"])
        assert saved["name"] == "自选"
        assert (saved["url"], saved["fallback_urls"]) == (target["url"], target["fallback_urls"])


def test_prefer_last_played_source_after_restart(tmp_path):
    from neos75screen.service.radio_stream import RadioStreams
    radio = RadioProvider(FeedHub(), cache_root=tmp_path)
    session = radio.invoke("play", {"id": "cnr2"})["session"]
    radio.invoke("report_player", {"status": "playing", "source": 1, "session": session})
    radio.invoke("report_player", {"status": "playing", "source": 0, "session": "stale"})
    radio = RadioProvider(FeedHub(), cache_root=tmp_path)
    radio.invoke("play")
    streams = RadioStreams()
    assert [s["index"] for s in streams.start(radio)["sources"]] == [1, 0]
    radio.invoke("report_player", {"status": "playing", "source": 0})
    assert [s["index"] for s in streams.start(radio)["sources"]] == [0, 1]


def test_stream_error_logs_reason_but_no_private_url_or_key(monkeypatch):
    from unittest.mock import Mock
    from neos75screen.service import radio_stream
    messages = []
    radio = RadioProvider(FeedHub(), log=messages.append)
    radio.set_stations([{"url": "https://example.org/private/stream?token=secret"}])
    radio.invoke("play")
    streams = radio_stream.RadioStreams()
    key = streams.start(radio)["sources"][0]["url"].removeprefix(radio_stream.PREFIX)
    monkeypatch.setattr(radio_stream, "open_public", Mock(side_effect=OSError("电台返回 HTTP 403")))
    handler = Mock()
    streams.serve(handler, key, radio, Mock())
    handler._json.assert_called_once_with(502, {"error": "电台返回 HTTP 403"})
    assert messages == ["网络电台 example.org · 电台返回 HTTP 403"]
