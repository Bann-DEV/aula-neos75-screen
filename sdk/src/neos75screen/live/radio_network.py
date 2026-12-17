"""Pinned public HTTP(S) connections for the radio directory, probes and audio streams."""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

USER_AGENT = "Neos75Radio/1.0 (+https://github.com/Tsukumi233/aula-neos75-screen)"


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
        if not candidates or not all(_public(addr[0]) for *_, addr in candidates):
            raise ValueError("仅允许公网电台地址")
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
