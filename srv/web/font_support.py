import hashlib
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from html import escape
from pathlib import Path


logger = logging.getLogger(__name__)
FONT_CACHE_LOCK = threading.RLock()
FONT_CACHE = {"stamp": 0.0, "fonts": {}}
FONT_CACHE_TTL = 300
SYSTEM_FONT_UPLOAD_DIR = Path(os.getenv("OPS_SYSTEM_FONT_DIR", "/usr/local/share/fonts/truetype/openpagingserver"))
MAX_FONT_UPLOAD_BYTES = 25 * 1024 * 1024
FONT_STAGING_PREFIX = ".ops-font-upload-"
FONT_SIGNATURES = {
    ".ttf": {b"\x00\x01\x00\x00", b"true"},
    ".otf": {b"OTTO", b"\x00\x01\x00\x00"},
    ".woff": {b"wOFF"},
    ".woff2": {b"wOF2"},
}
KNOWN_SIGNATURES = set().union(*FONT_SIGNATURES.values(), {b"ttcf"})
SANITIZER_SLOTS = threading.BoundedSemaphore(2)
GENERIC_FONTS = ("Arial", "Arial Black", "Comic Sans MS", "Courier New", "Georgia", "Impact", "Tahoma", "Times New Roman", "Trebuchet MS", "Verdana", "system-ui", "sans-serif", "serif", "monospace")
CSS_GENERIC_FONTS = {"system-ui", "sans-serif", "serif", "monospace"}


class InvalidFont(ValueError):
    pass


class FontSanitizerUnavailable(RuntimeError):
    pass


def font_sanitizer_executable():
    executable = shutil.which("ots-sanitize")
    if executable is not None:
        return executable
    try:
        from ots import OTS_SANITIZE
    except ImportError:
        OTS_SANITIZE = None
    if OTS_SANITIZE:
        executable = shutil.which(OTS_SANITIZE)
        if executable:
            return executable
    raise FontSanitizerUnavailable(
        "OpenType Sanitizer is unavailable. Install ots-sanitize in the web service environment "
        "or install the opentype-sanitizer Python package for the interpreter running Open Paging Server."
    )


def sanitize_font(raw, signatures):
    if len(raw) < 12 or raw[:4] not in signatures:
        raise InvalidFont()
    executable = font_sanitizer_executable()
    with SANITIZER_SLOTS, tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "source"
        output = Path(directory) / "sanitized"
        source.write_bytes(raw)
        result = subprocess.run(
            [executable, str(source), str(output)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        if result.returncode == 1:
            raise InvalidFont()
        if result.returncode != 0:
            raise RuntimeError("OpenType Sanitizer failed.")
        with output.open("rb") as stream:
            return stream.read(MAX_FONT_UPLOAD_BYTES + 1)


def _regular_font_stat(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("Font path is not a regular file.")
    return info


def _managed_subdirectory(path):
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_font(path, info):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        before = _fingerprint(os.fstat(stream.fileno()))
        expected = _fingerprint(info)
        if (before[:-1] if os.name == "nt" else before) != (expected[:-1] if os.name == "nt" else expected):
            raise OSError("Font changed while opening.")
        raw = stream.read(MAX_FONT_UPLOAD_BYTES + 1)
        if _fingerprint(os.fstat(stream.fileno())) != before:
            raise OSError("Font changed while reading.")
        return raw


def _font_identifier(path, info):
    source = f"{path}:{_fingerprint(info)}"
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]


def sanitize_stored_font(path, font_id=None):
    info = _regular_font_stat(path)
    if info.st_size > MAX_FONT_UPLOAD_BYTES or (font_id and _font_identifier(path, info) != font_id):
        raise InvalidFont()
    raw = _read_font(path, info)
    data = sanitize_font(raw, FONT_SIGNATURES[path.suffix.lower()])
    if len(data) > MAX_FONT_UPLOAD_BYTES or data[:4] not in FONT_SIGNATURES[".ttf"] | FONT_SIGNATURES[".otf"]:
        raise InvalidFont()
    return data


def remove_invalid_managed_fonts():
    root = SYSTEM_FONT_UPLOAD_DIR.absolute()
    try:
        if root.resolve() != root or not root.is_dir():
            return
    except (OSError, RuntimeError):
        return
    for directory, subdirs, filenames in os.walk(root):
        folder = Path(directory)
        subdirs[:] = [
            name for name in subdirs
            if not name.startswith(FONT_STAGING_PREFIX) and _managed_subdirectory(folder / name)
        ]
        for name in filenames:
            path = folder / name
            try:
                info = _regular_font_stat(path)
                raw = _read_font(path, info)
                if len(raw) > MAX_FONT_UPLOAD_BYTES and raw[:4] in KNOWN_SIGNATURES:
                    continue
                try:
                    sanitize_font(raw, KNOWN_SIGNATURES)
                except InvalidFont:
                    if path.resolve() == path and _fingerprint(_regular_font_stat(path)) == _fingerprint(info):
                        path.unlink()
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                continue


def _fontconfig_entries():
    fc_list = shutil.which("fc-list")
    if not fc_list:
        return
    try:
        result = subprocess.run(
            [fc_list, "--format=%{family}\t%{file}\n"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=10, check=True,
        )
    except subprocess.CalledProcessError as exc:
        logger.warning("fc-list failed (exit %s): %s", exc.returncode, exc.stderr.strip())
        return
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("fc-list failed: %s", exc)
        return
    for line in result.stdout.splitlines():
        family, separator, raw_path = line.partition("\t")
        if separator:
            yield Path(raw_path), family


def _font_directory_entries():
    for root in (
        SYSTEM_FONT_UPLOAD_DIR.absolute(),
        Path("/usr/local/share/fonts/truetype"),
        Path("/usr/share/fonts/truetype"),
        Path("/usr/local/share/fonts/opentype"),
        Path("/usr/share/fonts/opentype"),
    ):
        if not root.is_absolute() or root.resolve() != root:
            continue
        for directory, subdirs, filenames in os.walk(root):
            folder = Path(directory)
            subdirs[:] = [
                name for name in subdirs
                if not name.startswith(FONT_STAGING_PREFIX) and _managed_subdirectory(folder / name)
            ]
            for filename in filenames:
                yield folder / filename, ""


def _directory_font_family(path, data, fc_scan):
    if fc_scan:
        try:
            with tempfile.TemporaryDirectory() as directory:
                sanitized = Path(directory) / "font"
                sanitized.write_bytes(data)
                result = subprocess.run(
                    [fc_scan, "--format=%{family}", str(sanitized)],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=5, check=True,
                )
                if result.stdout.strip():
                    return result.stdout
        except (OSError, subprocess.SubprocessError):
            pass
    return path.stem


def _discover_system_fonts():
    font_sanitizer_executable()
    remove_invalid_managed_fonts()
    found = {}
    checked_paths = {}
    fc_scan = shutil.which("fc-scan")
    reported_sanitizer_error = False
    for entries in (_fontconfig_entries(), _font_directory_entries()):
        for path, family in entries:
            if not path.is_absolute() or path.suffix.lower() not in FONT_SIGNATURES:
                continue
            if any(part.startswith(FONT_STAGING_PREFIX) for part in path.parts):
                continue
            if path not in checked_paths:
                checked_paths[path] = None
                try:
                    token = _font_identifier(path, _regular_font_stat(path))
                    data = sanitize_stored_font(path, token)
                except (OSError, InvalidFont, subprocess.TimeoutExpired):
                    continue
                except RuntimeError as exc:
                    if not reported_sanitizer_error:
                        logger.warning("System font validation failed for %s: %s", path, exc)
                        reported_sanitizer_error = True
                    continue
                checked_paths[path] = {"id": token, "path": path}
                if not family:
                    family = _directory_font_family(path, data, fc_scan)
            if checked_paths[path] is None:
                continue
            for name in family.split(","):
                if name.strip():
                    found.setdefault(name.strip(), checked_paths[path])
    return found


def system_fonts():
    with FONT_CACHE_LOCK:
        if FONT_CACHE["stamp"] and (time_now() - FONT_CACHE["stamp"]) < FONT_CACHE_TTL:
            return {name: record for name, record in FONT_CACHE["fonts"].items() if _record_unchanged(record)}
        try:
            found = _discover_system_fonts()
        except (OSError, RuntimeError) as exc:
            logger.warning("System font discovery failed: %s", exc)
            found = {}
        FONT_CACHE["fonts"] = found
        FONT_CACHE["stamp"] = time_now()
        return dict(found)


def refresh_system_fonts():
    with FONT_CACHE_LOCK:
        FONT_CACHE["fonts"] = {}
        FONT_CACHE["stamp"] = 0.0
        return system_fonts()


def _record_unchanged(record):
    path = record["path"]
    try:
        return record["id"] == _font_identifier(path, _regular_font_stat(path))
    except OSError:
        return False


def font_css_string(name):
    value = "".join(char if char.isascii() and (char.isalnum() or char in " -_") else f"\\{ord(char):x} " for char in name)
    return f'"{value}"'


def font_face_css(name, record, *, preview=False):
    query = "?preview=1" if preview else ""
    return f'@font-face{{font-family:{font_css_string(name)};src:url("/message-fonts/{record["id"]}{query}");font-display:swap}}'


def time_now():
    import time
    return time.monotonic()


def message_font_picker(selected=""):
    fonts = system_fonts()
    browser_names = {name.casefold() for name in GENERIC_FONTS}
    server_names = sorted((name for name in fonts if name.casefold() not in browser_names), key=str.casefold)
    selected = str(selected or "").strip()
    options = ['<option value="">System default</option>']
    for label, names in (("Browser-native Fonts", GENERIC_FONTS), ("Server Fonts", server_names)):
        options.append(f'<option disabled>-- {label} --</option>')
        for name in names:
            escaped = escape(name)
            family = name if name in CSS_GENERIC_FONTS else escape(font_css_string(name))
            selection = " selected" if name == selected else ""
            options.append(f'<option value="{escaped}" style="font-family:{family},sans-serif"{selection}>{escaped}</option>')
    faces = "".join(font_face_css(name, fonts[name], preview=True) for name in server_names)
    return "".join(options), faces


def normalize_message_font(value):
    font = str(value or "").strip()
    if not font:
        return ""
    allowed = {name.lower(): name for name in (*GENERIC_FONTS, *system_fonts().keys())}
    return allowed.get(font.lower(), "")


def font_record_by_id(font_id):
    token = str(font_id or "").strip()
    if not token or len(token) != 24 or any(char not in "0123456789abcdef" for char in token.lower()):
        return None
    return next((record for record in system_fonts().values() if record["id"] == token), None)
