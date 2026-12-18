"""Short-lived, opaque media URLs. The service credential never enters a playlist or audio URL."""
from __future__ import annotations

import hmac
import re
import secrets
import socket
import threading
from collections import OrderedDict
from urllib.parse import urljoin, urlsplit

from ..live.radio_network import is_safe_stream_url, open_public

PREFIX = "/api/radio/play/"
PLAYLIST_LIMIT = 256 * 1024


def _hls(url):
    return urlsplit(url).path.lower().endswith((".m3u8", ".m3u"))


class RadioStreams:
    def __init__(self):
        self.lock = threading.Lock()
        self.resources = OrderedDict()
        self.session = None
        self._secret = secrets.token_bytes(32)

    def _register(self, session, url, playlist=False):
        if not is_safe_stream_url(url):
            raise ValueError("不支持的播放地址")
        with self.lock:
            if self.session != session:
                raise ValueError("电台已切换")
            # HLS.js compares the URI for overlapping sequence numbers on each
            # reload. Keep that URI stable without exposing the upstream URL.
            data = f"{session}\0{int(playlist)}\0{url}".encode()
            key = hmac.digest(self._secret, data, "sha256").hex()
            self.resources[key] = (session, url, playlist)
            self.resources.move_to_end(key)
            while len(self.resources) > 1024:
                self.resources.popitem(last=False)
            return PREFIX + key

    def start(self, provider):
        session, station = provider.playback()
        if not session:
            raise ValueError("电台未播放")
        with self.lock:
            if self.session != session:
                self.resources.clear()
                self.session = session
        urls = [station["url"], *station["fallback_urls"]]
        result = []
        for index, url in enumerate(urls):
            hls = _hls(url) or (index == 0 and station["format"] == "hls")
            result.append({"url": self._register(session, url, hls), "hls": hls, "index": index})
        result.sort(key=lambda entry: entry["index"] != station.get("preferred", 0))
        return {"sources": result, "station_id": station["id"], "session": session}

    def _playlist(self, session, base, raw):
        if len(raw) > PLAYLIST_LIMIT or not raw.startswith(b"#EXTM3U"):
            raise ValueError("无效的 HLS 列表")

        def local(ref):
            url = urljoin(base, ref)
            return self._register(session, url, _hls(url))

        lines = []
        for line in raw.decode("utf-8-sig").splitlines():
            line = line.strip()
            if line.startswith("#"):
                line = re.sub(r'URI="([^"]+)"', lambda m: 'URI="' + local(m[1]) + '"', line)
            elif line:
                line = local(line)
            lines.append(line)
        return ("\n".join(lines) + "\n").encode()

    def serve(self, handler, key, provider, stopping):
        with self.lock:
            resource = self.resources.get(key)
            if resource:
                # Keep the rolling media playlist alive even after thousands of segments.
                self.resources.move_to_end(key)
        if not resource or not provider.is_playing(resource[0]):
            handler._json(404, {"error": "播放已结束"})
            return
        session, url, playlist = resource
        handler.close_connection = True
        sent = False
        try:
            with open_public(url) as (upstream, final):
                content = upstream.headers.get_content_type()
                if playlist or _hls(final) or "mpegurl" in content:
                    data = self._playlist(session, final, upstream.read(PLAYLIST_LIMIT + 1))
                    handler._send(200, "application/vnd.apple.mpegurl", data)
                    return
                if not (content.startswith("audio/") or content in ("application/octet-stream", "video/mp2t",
                                                                   "video/mp4", "binary/octet-stream")):
                    raise ValueError("电台未返回音频")
                handler._headers(200, content, None)
                sent = True
                while not stopping.is_set() and provider.is_playing(session):
                    chunk = upstream.read1(16384)
                    if not chunk:
                        break
                    try:
                        handler.wfile.write(chunk)
                    except ConnectionError:
                        # The local player closed this request (stop, retune or seek).
                        return
        except (OSError, ValueError) as exc:
            # Browser media errors hide upstream failures. Never log signed URLs,
            # scoped keys, exception text from sockets, or playlist contents.
            if not provider.is_playing(session) or isinstance(exc, (BrokenPipeError, ConnectionAbortedError)):
                return
            if isinstance(exc, TimeoutError):
                reason = "连接或读取超时"
            elif isinstance(exc, socket.gaierror):
                reason = "域名解析失败"
            elif isinstance(exc, ValueError) and str(exc).startswith(("电台", "仅允许", "无效的", "不支持的")):
                reason = str(exc)
            elif isinstance(exc, OSError) and str(exc).startswith(("电台", "无法")):
                reason = str(exc)
            else:
                reason = "音频连接中断" if sent else "无法连接音源"
            provider.log(f"网络电台 {urlsplit(url).hostname} · {reason}")
            if not sent:
                handler._json(502, {"error": reason})
