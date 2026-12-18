"""Pinned public HTTP(S) connections for the radio directory, probes and audio streams."""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.request
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

USER_AGENT = "Neos75Radio/1.0 (+https://github.com/Tsukumi233/aula-neos75-screen)"

# Only these fixed HTTPS origins may use a proxy's synthetic DNS answers.
# Never derive this set from a station's editable "builtin" flag, a redirect,
# a search result or a playlist. Recheck each hop, including HLS segments.
_PROXY_HOSTS = frozenset({
    "ngcdn001.cnr.cn", "ngcdn002.cnr.cn", "ls.qingting.fm",
    "ls-hw-ot.qtfm.cn", "stm.rthk.hk", "rthkradio2-live.akamaized.net",
    "ice1.somafm.com", "ice2.somafm.com", "stream.nightride.fm",
    "knkx-live-a.edge.audiocdn.com",
    "de1.api.radio-browser.info", "nl1.api.radio-browser.info", "at1.api.radio-browser.info",
})
_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")


def _system_proxy(host: str) -> tuple[str, int] | None:
    """Use a configured HTTP CONNECT proxy for HTTPS. TUN-only setups need no proxy."""
    proxy = urllib.request.getproxies().get("https")
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    try:
        dest = urlsplit(proxy)
        if dest.scheme == "http" and dest.hostname and dest.username is None:
            return dest.hostname, dest.port or 80
    except ValueError:
        pass
    return None


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def is_safe_stream_url(raw: object) -> bool:
    """Offline syntax check. DNS results must also be checked at connection time."""
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        return False
    if any(ord(c) < 33 or c == '\\' for c in raw):
        return False
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in ("http", "https") or not host or parts.port == 0
                or parts.username is not None or "%" in host or host == "localhost"
                or host.endswith((".local", ".localhost", ".localdomain"))):
            return False
    except ValueError:
        return False
    try:
        return _public(host)
    except ValueError:
        return "." in host and ":" not in host


class _Connection(http.client.HTTPConnection):
    def __init__(self, parts, timeout):
        self.secure = parts.scheme == "https"
        self.default_port = 443 if self.secure else 80
        super().__init__(parts.hostname.encode("idna").decode(), parts.port, timeout=timeout)

    def connect(self):
        candidates = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        addresses = [addr[0] for *_, addr in candidates]
        trusted = self.secure and self.port == 443 and self.host in _PROXY_HOSTS
        synthetic = addresses and all(ipaddress.ip_address(ip) in _FAKE_IP for ip in addresses)
        if synthetic and not trusted:
            raise ValueError("电台域名返回虚拟 IP，请在代理中为该域名启用真实 DNS")
        if not addresses or (not synthetic and not all(map(_public, addresses))):
            raise ValueError("仅允许公网电台地址")
        if trusted and (proxy := _system_proxy(self.host)):
            tunnel = http.client.HTTPSConnection(*proxy, timeout=self.timeout)
            tunnel.set_tunnel(self.host, self.port)
            try:
                tunnel.connect()
                self.sock, tunnel.sock = tunnel.sock, None
                return
            except OSError as exc:
                raise OSError("无法通过系统代理连接电台") from exc
            finally:
                tunnel.close()
        # Use the exact resolved socket address. Preserve the hostname for Host, TLS and SNI.
        last = None
        for family, kind, protocol, _, address in candidates[:4]:
            sock = socket.socket(family, kind, protocol)
            try:
                sock.settimeout(self.timeout)
                sock.connect(address)
                if self.secure:
                    sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
                self.sock = sock
                return
            except OSError as exc:
                sock.close()
                last = exc
        raise OSError("无法连接电台") from last


@contextmanager
def open_public(url: str, timeout: float = 8, *, probe: bool = False):
    for _ in range(5):
        if not is_safe_stream_url(url):
            raise ValueError("无效的公网地址")
        parts = urlsplit(url)
        conn = _Connection(parts, timeout)
        try:
            target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            conn.request("GET", target, headers={"User-Agent": USER_AGENT, "Accept": "*/*",
                                                "Icy-MetaData": "1" if probe else "0"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status != 200:
                    raise OSError(f"电台返回 HTTP {response.status}")
                yield response, url
                return
        except http.client.HTTPException as exc:
            raise OSError("电台响应异常") from exc
        finally:
            conn.close()
    raise ValueError("电台重定向过多")
