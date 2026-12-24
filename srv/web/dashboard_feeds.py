import http.client
import ipaddress
import socket
import ssl
import time
from contextlib import closing
from urllib.parse import urljoin, urlsplit, urlunsplit


def fetch_feed(url):
    deadline = time.monotonic() + 12
    for _ in range(5):
        if not isinstance(url, str) or len(url) > 2048 or any(ord(c) < 33 for c in url):
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in ("http", "https") or not host or parts.username is not None
                or "%" in host or "\\" in host or not host.isascii()):
            raise ValueError
        secure = parts.scheme == "https"
        port = 443 if secure else 80
        if parts.port not in (None, port):
            raise ValueError
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for family, kind, protocol, _, address in sorted(addresses, key=lambda row: row[0] != socket.AF_INET):
            ip = ipaddress.ip_address(address[0])
            if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                    or ip.is_link_local or getattr(ip, "ipv4_mapped", None)):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            with closing(http.client.HTTPConnection(host, port)) as conn:
                conn.sock = socket.socket(family, kind, protocol)
                conn.sock.settimeout(min(4, remaining))
                try:
                    conn.sock.connect(address)
                except OSError:
                    continue
                if secure:
                    conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
                path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
                conn.request("GET", path, headers={
                    "Host": f"[{host}]" if ":" in host else host,
                    "User-Agent": "OpenPagingServer/1.0 RSS Reader",
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, */*",
                })
                with conn.getresponse() as response:
                    if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                        url = urljoin(url, response.getheader("Location"))
                        break
                    if response.status != 200:
                        raise OSError
                    body = bytearray()
                    while chunk := response.read1(65536):
                        if time.monotonic() > deadline:
                            raise TimeoutError
                        body.extend(chunk)
                        if len(body) > 2097152:
                            raise ValueError
                    return url, body.decode("utf-8-sig", errors="replace")
        else:
            raise OSError
    raise ValueError
