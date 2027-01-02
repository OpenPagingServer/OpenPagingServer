import base64
import hashlib
import html
import os
import secrets
import stat
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import unquote

from srv import developer_mode_enabled, print_developer_log
from srv.web.branding import ACCENT_COLORS, ACCENT_COLOR_COOKIE, OFFLINE_PRODUCT_COOKIE, accent_color_key


OVERRIDE_PATH = "/.well-known/openpagingserver/integrity-ignore"
DEFAULT_PRODUCT_NAME = "Open Paging Server"
STATUS_FONT = base64.b64encode(
    (Path(__file__).parent / "assets" / "roboto" / "Roboto-Status.woff2").read_bytes()
).decode("ascii")
STATUS_ACCENTS = "\n".join(
    (":root," if key == "orange" else "")
    + f'html[data-status-accent="{key}"]{{--status-accent:{accent};--status-hover:{hover};--status-on-accent:{text}}}'
    for key, (accent, hover, text) in ACCENT_COLORS.items()
)
STATUS_PAGE = """
<!doctype html>
<html lang="en" data-status-accent="{accent}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5">
<title>{title}</title>
<style>
@font-face{font-family:Roboto;src:url(data:font/woff2;base64,{font}) format("woff2");font-weight:100 900;font-display:swap}
{accents}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#fff;color:#212121;font:16px/1.5 Roboto,Arial,sans-serif}
main{max-width:34rem;padding:2rem;text-align:center}
svg{display:block;width:72px;height:72px;margin:0 auto 1rem}
h1{font-size:1.5rem;font-weight:500;margin:0}
p{margin:.75rem 0 1.5rem}
summary{cursor:pointer;font-size:.875rem;font-weight:600}
button,.status-button{display:inline-flex;align-items:center;justify-content:center;min-height:40px;margin-top:1rem;padding:0 24px;border:0;border-radius:999px;background:var(--status-accent);color:var(--status-on-accent);font:500 14px/1.4 Roboto,Arial,sans-serif;text-decoration:none;cursor:pointer}
button:hover,.status-button:hover{background:var(--status-hover)}
button:focus-visible,.status-button:focus-visible{outline:2px solid var(--status-accent);outline-offset:3px}
details{margin-top:1.5rem}
@media(prefers-color-scheme:dark){body{background:#242424;color:#eee}}
</style>
<main>
<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#C62828" d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z"/></svg>
{content}
</main>
</html>
""".replace("{font}", STATUS_FONT).replace("{accents}", STATUS_ACCENTS)
ERROR_PAGE = STATUS_PAGE.replace("{content}", """\
<h1>System integrity compromised</h1>
<p>The server's code changed while the server was running. This may have been the result of a manual system update or unauthorized access. Changing system code while running can cause errors or introduce security issues. Contact your system administrator for help. The service will need to be restarted in order to continue using it.</p>
<a class="status-button" href="">Try again</a>
{advanced}""")
ADVANCED_OPTIONS = """
<details>
<summary>ADVANCED OPTIONS</summary>
<button type="button" id="ignore-integrity">Ignore (DEVMODE)</button>
<div role="status" id="override-status"></div>
</details>
<script nonce="{token}">
document.getElementById('ignore-integrity').addEventListener('click', async () => {{
    if (!window.confirm('WARNING! Changing code while running could cause errors. Continue?')) return
    try {{
        const response = await fetch('{path}', {{method: 'POST', headers: {{'X-Ops-Integrity-Token': '{token}'}}}})
        if (!response.ok) throw new Error()
        window.location.replace(window.location.href)
    }} catch {{
        document.getElementById('override-status').textContent = 'Could not ignore the integrity error.'
    }}
}})
</script>
"""


def project_fingerprints(root, file_hashes=None):
    fingerprints = {}
    current_hashes = {}
    cache_before = time.time_ns() - 1_000_000_000 if file_hashes is not None else 0

    def walk(folder):
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.name in {".env", ".git", "__pycache__"}:
                    continue
                if folder == root and entry.name in {"runtime", ".venv", "venv", "env"}:
                    if entry.name == "runtime" or (root / entry.name / "pyvenv.cfg").is_file():
                        continue
                path = folder / entry.name
                relative = path.relative_to(root).as_posix()
                if entry.is_symlink() or getattr(path, "is_junction", lambda: False)():
                    kind = b"link"
                    content = os.fsencode(os.readlink(path))
                elif entry.is_dir(follow_symlinks=False):
                    walk(path)
                    continue
                else:
                    file_stat = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(file_stat.st_mode):
                        continue
                    kind = b"file"
                    cacheable = file_hashes is not None and file_stat.st_ctime_ns < cache_before
                    if cacheable:
                        signature = (file_stat.st_dev, file_stat.st_ino, file_stat.st_mode,
                                     file_stat.st_size, file_stat.st_mtime_ns, file_stat.st_ctime_ns)
                        cached_signature, cached_hash = file_hashes.get(relative, (None, None))
                    else:
                        signature, cached_signature, cached_hash = None, None, None
                    if cached_hash is not None and signature == cached_signature:
                        content = cached_hash
                    else:
                        file_hash = hashlib.sha256()
                        with path.open("rb") as source:
                            for block in iter(lambda: source.read(256 * 1024), b""):
                                file_hash.update(block)
                        content = file_hash.digest()
                    if cacheable:
                        current_hashes[relative] = (signature, content)
                fingerprints[relative] = (kind, content)

    walk(root)
    if file_hashes is not None:
        file_hashes.clear()
        file_hashes.update(current_hashes)
    return fingerprints


class IntegrityGuard:
    def __init__(self, root):
        self.root = root
        self.developer_mode = developer_mode_enabled()
        self.token = secrets.token_urlsafe(32)
        self.compromised = threading.Event()
        self.ignored = threading.Event()
        self.file_hashes = {} if sys.platform == "linux" and getattr(sys, "frozen", False) else None
        try:
            self.baseline = project_fingerprints(root, self.file_hashes)
        except OSError as exc:
            self.trip(str(exc))
        else:
            threading.Thread(target=self.watch, name="webd-integrity", daemon=True).start()

    def trip(self, reason):
        self.compromised.set()
        print_developer_log(f"webd locked because project integrity could not be verified ({reason})", flush=True)

    def watch(self):
        while not self.compromised.wait(1):
            try:
                current = project_fingerprints(self.root, self.file_hashes)
            except OSError as exc:
                self.trip(str(exc))
                return
            if current != self.baseline:
                changed = min(
                    path for path in current.keys() | self.baseline.keys()
                    if current.get(path) != self.baseline.get(path)
                )
                self.trip(f"detected a change to {changed!r}")
                return

    def response(self, method, path, token, cookie_header=""):
        if not self.compromised.is_set():
            return None
        if path == OVERRIDE_PATH and self.developer_mode and method == "POST":
            if secrets.compare_digest(token.encode("utf-8"), self.token.encode("ascii")):
                if not self.ignored.is_set():
                    self.ignored.set()
                    print_developer_log("webd integrity lockout ignored in developer mode", flush=True)
                return "204 No Content", [("Cache-Control", "no-store")], b""
        if self.ignored.is_set():
            return None
        advanced = ADVANCED_OPTIONS.format(token=self.token, path=OVERRIDE_PATH) if self.developer_mode else ""
        cookies = SimpleCookie()
        try:
            cookies.load(cookie_header)
        except CookieError:
            cookies.clear()
        product = cookies.get(OFFLINE_PRODUCT_COOKIE)
        title = unquote(product.value) if product else ""
        accent = cookies.get(ACCENT_COLOR_COOKIE)
        body = (
            ERROR_PAGE.replace("{advanced}", advanced)
            .replace("{accent}", accent_color_key(accent.value if accent else None))
            .replace("{title}", html.escape(title or DEFAULT_PRODUCT_NAME))
            .encode("utf-8")
        )
        policy = "default-src 'none'; style-src 'unsafe-inline'; font-src data:; frame-ancestors 'none'; base-uri 'none'"
        if self.developer_mode:
            policy += f"; script-src 'nonce-{self.token}'; connect-src 'self'"
        headers = [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("Content-Security-Policy", policy),
        ]
        return "503 Service Unavailable", headers, body if method != "HEAD" else b""

    def wrap(self, app):
        def guarded(environ, start_response):
            response = self.response(
                environ["REQUEST_METHOD"],
                environ.get("PATH_INFO", ""),
                environ.get("HTTP_X_OPS_INTEGRITY_TOKEN", ""),
                environ.get("HTTP_COOKIE", ""),
            )
            if response is None:
                return app(environ, start_response)
            status, headers, body = response
            start_response(status, headers)
            return [body]

        return guarded
