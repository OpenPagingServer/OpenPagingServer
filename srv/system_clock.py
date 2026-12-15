"""Host clock management through systemd-timedated and systemd-timesyncd."""

from datetime import datetime
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


TIMESYNCD_UNIT = "systemd-timesyncd.service"
TIMESYNCD_OVERRIDE = Path("/etc/systemd/timesyncd.conf.d/90-openpagingserver.conf")
CLOCK_LOCK = Lock()


class ClockError(RuntimeError):
    pass


def run_clock_command(*arguments):
    try:
        result = subprocess.run(
            arguments, capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=8, env={**os.environ, "LC_ALL": "C", "SYSTEMD_PAGER": "cat"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ClockError(f"Could not run {arguments[0]}: {exc}") from exc
    if result.returncode:
        raise ClockError(result.stderr.strip() or f"{arguments[0]} exited with status {result.returncode}.")
    return result.stdout.strip()


def clock_properties(*arguments):
    return dict(line.split("=", 1) for line in run_clock_command(*arguments).splitlines() if "=" in line)


def host_clock():
    if sys.platform != "linux":
        return {}
    try:
        return clock_properties(
            "timedatectl", "--no-ask-password", "--all", "show",
            "--property=Timezone", "--property=LocalRTC", "--property=CanNTP",
            "--property=NTP", "--property=NTPSynchronized", "--property=RTCTimeUSec",
        )
    except ClockError:
        return {}


def time_zones():
    return run_clock_command("timedatectl", "--no-ask-password", "list-timezones").splitlines()


def save_clock_settings(zone, rtc_mode, sync_mode=None, manual_time="", servers=None, restore_servers=False, elapsed=0):
    with CLOCK_LOCK:
        state = host_clock()
        current_zone = state.get("Timezone")
        if not current_zone:
            raise ClockError("systemd-timedated is unavailable.")
        if zone != current_zone and zone not in time_zones():
            raise ValueError("Choose a valid system time zone.")
        if rtc_mode not in {"0", "1"}:
            raise ValueError("Choose a hardware clock mode.")
        if sync_mode is not None and (sync_mode not in {"0", "1"} or state.get("CanNTP") != "yes"):
            raise ValueError("Automatic time synchronization is unavailable.")

        current_sync = "1" if state.get("NTP") == "yes" else "0"
        if manual_time and (sync_mode if sync_mode is not None else current_sync) == "1":
            raise ValueError("Turn off automatic synchronization before setting the time.")
        timestamp = None
        if manual_time:
            if elapsed < 0:
                raise ValueError("Elapsed time must be positive.")
            initial = manual_timestamp(manual_time, zone)
            timestamp = f"@{int(initial[1:]) + elapsed}"

        update_servers = False
        override = None
        if servers is not None or restore_servers:
            if not timesyncd_installed():
                raise ClockError("systemd-timesyncd is unavailable.")
            configured = configured_time_servers()
            if restore_servers:
                update_servers = configured is not None
            else:
                primary, fallback = map(validate_servers, servers)
                effective = configured if configured is not None else effective_time_servers(timesyncd_status())
                if (primary, fallback) != (effective.get("NTP", ""), effective.get("FallbackNTP", "")):
                    update_servers = True
                    override = f"[Time]\nNTP=\nNTP={primary}\nFallbackNTP=\nFallbackNTP={fallback}\n".encode()

        current_rtc = "1" if state.get("LocalRTC") == "yes" else "0"
        applied = []
        try:
            if sync_mode == "0" and current_sync == "1":
                run_clock_command("timedatectl", "--no-ask-password", "set-ntp", "0")
                applied.append("automatic synchronization")
            if zone != current_zone:
                run_clock_command("timedatectl", "--no-ask-password", "set-timezone", zone)
                applied.append("time zone")
            if rtc_mode != current_rtc:
                run_clock_command("timedatectl", "--no-ask-password", "set-local-rtc", rtc_mode)
                applied.append("hardware clock mode")
            if update_servers:
                apply_timesyncd_override(override)
                applied.append("time servers")
            if sync_mode == "1" and current_sync == "0":
                run_clock_command("timedatectl", "--no-ask-password", "set-ntp", "1")
            if timestamp:
                run_clock_command("timedatectl", "--no-ask-password", "set-time", timestamp)
        except (ClockError, OSError) as exc:
            if applied:
                raise ClockError(f"{exc} Changes already applied: {', '.join(applied)}.") from exc
            raise


def manual_timestamp(value, zone_name):
    try:
        local = datetime.fromisoformat(value)
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Enter a valid local date and time.") from exc
    if "T" not in value or local.tzinfo is not None:
        raise ValueError("Enter a local date and time in the system time zone.")
    candidates = set()
    for fold in (0, 1):
        stamp = int(local.replace(tzinfo=zone, fold=fold).timestamp())
        if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) == local:
            candidates.add(stamp)
    if len(candidates) != 1:
        raise ValueError("This local time is skipped or repeated by a time zone change. Choose an unambiguous time.")
    stamp = candidates.pop()
    if stamp < 0:
        raise ValueError("Choose a date on or after the Unix epoch (1970-01-01 UTC).")
    return f"@{stamp}"


def timesyncd_installed():
    try:
        return run_clock_command("systemctl", "show", "--value", "--property=LoadState", TIMESYNCD_UNIT) == "loaded"
    except ClockError:
        return False


def timesyncd_status():
    try:
        return clock_properties("timedatectl", "--no-ask-password", "show-timesync", "--all")
    except ClockError:
        return {}


def configured_time_servers():
    try:
        config = TIMESYNCD_OVERRIDE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return {
        name: value for name, value in (
            line.split("=", 1) for line in config.splitlines() if "=" in line
        )
    }


def effective_time_servers(status):
    if status:
        return {"NTP": status.get("SystemNTPServers", ""), "FallbackNTP": status.get("FallbackNTPServers", "")}

    values = {"NTP": "", "FallbackNTP": ""}
    try:
        config = run_clock_command("systemd-analyze", "cat-config", "systemd/timesyncd.conf")
    except ClockError:
        return values
    section = ""
    for line in config.replace(chr(92) + "\n", " ").splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif section == "Time":
            key, separator, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if separator and key in values:
                values[key] = f"{values[key]} {value}".strip() if value else ""
    return values


def validate_servers(value):
    if len(value) > 4096:
        raise ValueError("The time server list is too long.")
    servers = value.split()
    for server in servers:
        try:
            ipaddress.ip_address(server)
            if "%" not in server:
                continue
        except ValueError:
            pass
        if len(server) > 254 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in server.removesuffix(".").split(".")
        ):
            raise ValueError(f"Invalid time server: {server}")
    return " ".join(dict.fromkeys(servers))


def write_timesyncd_override(content):
    if content is None:
        TIMESYNCD_OVERRIDE.unlink(missing_ok=True)
        return
    TIMESYNCD_OVERRIDE.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(dir=TIMESYNCD_OVERRIDE.parent, delete=False)
    path = Path(temporary.name)
    try:
        with temporary:
            temporary.write(content)
        os.chmod(path, 0o644)
        os.replace(path, TIMESYNCD_OVERRIDE)
    finally:
        path.unlink(missing_ok=True)


def apply_timesyncd_override(content):
    try:
        try:
            previous = TIMESYNCD_OVERRIDE.read_bytes()
        except FileNotFoundError:
            previous = None
        if previous == content:
            return
        write_timesyncd_override(content)
        try:
            run_clock_command("systemctl", "--no-ask-password", "try-restart", TIMESYNCD_UNIT)
        except ClockError as exc:
            try:
                write_timesyncd_override(previous)
                run_clock_command("systemctl", "--no-ask-password", "try-restart", TIMESYNCD_UNIT)
            except (OSError, ClockError) as recovery:
                raise ClockError(f"{exc} Could not restore the previous time service state: {recovery}") from recovery
            raise
    except OSError as exc:
        raise ClockError(f"Could not update the systemd-timesyncd configuration: {exc}") from exc
