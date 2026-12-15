"""Write plugin-created files through the Assets upload validation rules."""
import base64
import http.client
import ipaddress
import os
import socket
import ssl
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def download_asset(url, grants, target, limit):
    from srv.plugins import network_permission

    if not {"local_network", "internet"} & grants:
        raise ValueError("The asset download requires a network permission.")
    if not isinstance(url, str) or len(url) > 2048 or any(ord(char) < 33 for char in url):
        raise ValueError("Provide a valid HTTP or HTTPS asset URL.")
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.fragment or "%" in parts.hostname):
        raise ValueError("Provide an HTTP or HTTPS asset URL without credentials or a fragment.")
    secure = parts.scheme == "https"
    port = parts.port if parts.port is not None else (443 if secure else 80)
    host = parts.hostname.encode("idna").decode("ascii")
    deadline = time.monotonic() + 10
    for family, kind, protocol, _, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        try:
            permission = network_permission(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
        if permission in grants:
            break
    else:
        raise ValueError("The asset host requires an approved network destination and permission.")

    with closing(http.client.HTTPConnection(host, port, timeout=2)) as connection:
        connection.sock = socket.socket(family, kind, protocol)
        connection.sock.settimeout(2)
        connection.sock.connect(sockaddr)
        if secure:
            connection.sock = ssl.create_default_context().wrap_socket(connection.sock, server_hostname=host)
        default_port = 443 if secure else 80
        authority = f"[{host}]" if ":" in host else host
        if port != default_port:
            authority = f"{authority}:{port}"
        path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
        connection.request("GET", path, headers={"Host": authority, "Accept-Encoding": "identity"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"Asset download requires HTTP 200. The server returned {response.status}.")
            expected = response.length
            if expected is not None and expected > limit:
                raise ValueError("The asset exceeds the upload size limit.")
            size = 0
            with target.open("wb") as stream:
                while True:
                    if time.monotonic() >= deadline:
                        raise ValueError("The asset download timed out.")
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise ValueError("The asset exceeds the upload size limit.")
                    stream.write(chunk)
            if expected is not None and size != expected:
                raise ValueError("The asset download ended before the full file arrived.")


def create_asset(command, grants):
    from srv.web.app import ASSET_DIR
    from srv.web.pages.assets.index import ALLOWED_EXTS, MAX_UPLOAD_BYTES, asset_ext, clean_asset_name, validate_asset_file

    name = command.get("name")
    if not isinstance(name, str) or not 1 <= len(name) <= 240 or clean_asset_name(name) != name:
        raise ValueError("Provide a valid asset filename.")
    if asset_ext(name) not in ALLOWED_EXTS:
        raise ValueError("Only txt, jpg, png, bmp, wav, and mp3 files are allowed.")
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    target = ASSET_DIR.resolve() / name
    if target.exists() or target.is_symlink():
        raise ValueError("An asset with that name already exists.")
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        staging = Path(folder) / "upload"
        if command["op"] == "assets.download":
            download_asset(command.get("url"), grants, staging, MAX_UPLOAD_BYTES)
        elif isinstance(command.get("base64"), str) and "text" not in command:
            staging.write_bytes(base64.b64decode(command["base64"], validate=True))
        elif "base64" not in command and isinstance(command.get("text"), str):
            staging.write_text(command["text"], encoding="utf-8", newline="")
        else:
            raise ValueError("Provide either asset text or base64 contents.")
        error = validate_asset_file(staging, name)
        if error:
            raise ValueError(error)
        size = staging.stat().st_size
        try:
            os.link(staging, target)
        except FileExistsError as exc:
            raise ValueError("An asset with that name already exists.") from exc
    return {"name": name, "size": size}
