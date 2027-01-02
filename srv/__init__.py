import errno
import os
import shutil
import sys
import threading
import time
from pathlib import Path


_DEBUG_LOG_CLEANUP_LOCK = threading.Lock()
_DEBUG_LOG_CLEANUP_LAST_CHECK = 0.0
DEBUG_LOG_MINIMUM_SIZE_BYTES = 10 * 1024 * 1024
DEBUG_LOG_MINIMUM_AGE_SECONDS = 7 * 24 * 60 * 60


PRODUCTION_WARNING = (
    "WARNING! Developer mode is enabled on this system. "
    "Do not use this system for production use."
)
DASHBOARD_WARNING = (
    "WARNING! Developer mode is enabled on this system. "
    "Production use of this system is not recommended or supported. "
    "Please contact your system admin for info."
)
ADMIN_ROLE_VALUES = {"admin", "tempadmin"}


def configuration_directory(source_directory):
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return source_directory


def is_admin_user(user):
    return str((user or {}).get("role") or "").strip().lower() in ADMIN_ROLE_VALUES


def developer_mode_enabled():
    return os.getenv("DEV_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def developer_log_message(message):
    if developer_mode_enabled() and message:
        message = str(message)
        if not message.startswith(PRODUCTION_WARNING + "\n"):
            return PRODUCTION_WARNING + "\n" + message
    return message


def developer_short_message(message):
    if developer_mode_enabled() and message:
        text = str(message).rstrip()
        if text and text != "DEVMODE" and not text.endswith(" DEVMODE"):
            return text + " DEVMODE"
    return message


def print_developer_log(message, **kwargs):
    print(developer_log_message(message), **kwargs)


def write_daemon_debug_log(filename, timestamp, message):
    directory = (
        Path(os.getenv("LOCALAPPDATA") or Path.home()) / "OpenPagingServer" / "Logs"
        if os.name == "nt"
        else Path("/var/log/openpagingserver")
    )
    line = f"[{timestamp}] {developer_log_message(message)}"
    try:
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
        with (directory / filename).open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        print(f"{line} (could not write {directory / filename}: {exc})", file=sys.stderr, flush=True)


def filter_developer_log(record):
    if developer_mode_enabled() and record.msg:
        record.msg = developer_log_message(record.msg)
    return True


def is_disk_full_error(error):
    pending = [error]
    visited = set()
    full_codes = {errno.ENOSPC}
    if os.name == "nt":
        full_codes.add(112)
    if hasattr(errno, "EDQUOT"):
        full_codes.add(errno.EDQUOT)
    while pending:
        current = pending.pop()
        if current is None or id(current) in visited:
            continue
        visited.add(id(current))
        code = getattr(current, "errno", None)
        if code in full_codes:
            return True
        text = str(current).lower()
        if any(
            phrase in text
            for phrase in ("no space left", "disk full", "database or disk is full", "quota exceeded")
        ):
            return True
        for value in getattr(current, "args", ()):
            if isinstance(value, BaseException):
                pending.append(value)
        for name in ("__cause__", "__context__", "orig"):
            nested = getattr(current, name, None)
            if isinstance(nested, BaseException):
                pending.append(nested)
    return False


def disk_usage_percentage(path):
    usage = shutil.disk_usage(path)
    if usage.total <= 0:
        return 0.0
    return usage.used * 100.0 / usage.total


def cleanup_old_debug_logs_if_disk_full(base_path):
    global _DEBUG_LOG_CLEANUP_LAST_CHECK

    if (
        os.name != "posix"
        or os.getenv("DEBUG", "").strip().lower() != "true"
        or os.getenv("DEBUG_DONT_DELETE_LOGS", "").strip().lower() == "true"
    ):
        return 0

    with _DEBUG_LOG_CLEANUP_LOCK:
        now_monotonic = time.monotonic()
        if now_monotonic - _DEBUG_LOG_CLEANUP_LAST_CHECK < 15 * 60:
            return 0
        try:
            usage = shutil.disk_usage(base_path)
            if usage.total <= 0 or usage.used / usage.total < 0.98:
                return 0
            log_directory = Path("/var/log/openpagingserver")
            if log_directory.is_symlink() or not log_directory.is_dir():
                return 0
            if log_directory.stat().st_dev != Path(base_path).stat().st_dev:
                return 0
        except OSError:
            return 0
        _DEBUG_LOG_CLEANUP_LAST_CHECK = now_monotonic

        cutoff = time.time() - DEBUG_LOG_MINIMUM_AGE_SECONDS
        candidates = []
        try:
            for entry in log_directory.iterdir():
                if entry.is_symlink() or not (
                    entry.name.endswith("_debug.log") or entry.name == "endpoint_dispatch.log"
                ):
                    continue
                try:
                    info = entry.stat()
                except OSError:
                    continue
                if info.st_mtime <= cutoff and info.st_size >= DEBUG_LOG_MINIMUM_SIZE_BYTES:
                    candidates.append((info.st_size, info.st_mtime, entry))
        except OSError:
            return 0

        removed = 0
        for _size, _modified, path in sorted(candidates, key=lambda item: (-item[0], item[1])):
            try:
                current = shutil.disk_usage(base_path)
                if current.total <= 0 or current.used / current.total < 0.98:
                    break
                path.unlink()
                removed += 1
            except OSError:
                continue
        return removed
