"""Partition history exports and keep short-lived snapshots of split reports."""

from contextlib import closing
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from socket import gethostname
import sqlite3
import time
from uuid import uuid4

from active_broadcast_store import RUNTIME_DIR


MIB = 1024 * 1024
PLAN_TTL = 30 * 60
TOKEN_PATTERN = re.compile(r"[0-9a-f]{32}")


def available_memory():
    amounts = []
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                amounts.append(int(line.split()[1]) * 1024)
                break
    except (OSError, ValueError, IndexError):
        pass
    for capacity, usage in (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        try:
            limit = int(Path(capacity).read_text(encoding="ascii"))
            used = int(Path(usage).read_text(encoding="ascii"))
            if 0 < limit < (1 << 60):
                amounts.append(max(0, limit - used))
        except (OSError, ValueError):
            pass
    if not amounts and hasattr(os, "sysconf"):
        try:
            amounts.append(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (OSError, ValueError):
            pass
    return min(amounts) if amounts else 384 * MIB


def export_budget():
    return max(2 * MIB, min(24 * MIB, available_memory() // 24))


def report_chunks(records, columns, budget):
    text_fields = {"broadcast": "name", "short": "shortmessage", "long": "longmessage", "audio": "audio"}
    kept = {"id", "name", "type", "runtime_kind", "groups", "template_id", "sender", "issued", "expires", "expires_rule"}
    kept.update(text_fields[key] for key in columns if key in text_fields)
    kept.update(set(columns) & {"icon", "image"})
    if "audio" in columns:
        kept.add("page_recording")
    def weighted_records():
        for record in records:
            stripped = {key: record.get(key) for key in kept}
            weight = 1024 + 700 * len(columns)
            for key in columns:
                value = stripped.get(text_fields.get(key, key))
                if not value:
                    continue
                if key in {"icon", "image"}:
                    weight += 320 * 1024
                elif key in text_fields:
                    value = str(value)
                    weight += 12 * len(value.encode("utf-8")) + 128 * value.count("\n")
            yield stripped, weight

    return budgeted_chunks(weighted_records(), budget)


def budgeted_chunks(weighted_records, budget):
    chunk = []
    cost = 0
    for record, weight in weighted_records:
        if chunk and cost + weight > budget:
            yield chunk
            chunk = []
            cost = 0
        chunk.append(record)
        cost += weight
    if chunk:
        yield chunk


def record_date_bounds(records, date_field="issued"):
    dates = [record[date_field] for record in records if record.get(date_field)]
    return (dates[-1], dates[0]) if dates else (None, None)


def report_filename(start, end, part=None, *, prefix="BroadcastHistory"):
    def stamp(value):
        if isinstance(value, (date, datetime)):
            return value.strftime("%Y%m%d")
        try:
            return datetime.fromisoformat(str(value)).strftime("%Y%m%d")
        except ValueError:
            return "NA"
    host = re.sub(r"[^A-Za-z0-9._-]+", "_", gethostname()) or "server"
    suffix = f"-part{part:02d}" if part is not None else ""
    return f"{prefix}_{host}_{stamp(start)}-{stamp(end)}{suffix}.pdf"


def plan_directory():
    path = RUNTIME_DIR / "history-reports"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def save_report_plan(user_id, chunks, metadata, *, date_field="issued"):
    root = plan_directory()
    now = time.time()
    for old in root.glob("*.sqlite"):
        try:
            if old.stat().st_mtime < now - PLAN_TTL:
                old.unlink(missing_ok=True)
        except OSError:
            pass
    token = uuid4().hex
    path = root / f"{token}.sqlite"
    newest = oldest = None
    try:
        with closing(sqlite3.connect(path)) as store, store:
            store.execute("CREATE TABLE parts (ordinal INTEGER PRIMARY KEY, records TEXT NOT NULL)")
            store.execute("CREATE TABLE plan (owner TEXT NOT NULL, details TEXT NOT NULL)")
            for ordinal, records in enumerate(chunks, 1):
                first, last = record_date_bounds(records, date_field)
                newest = newest or last
                oldest = first or oldest
                store.execute("INSERT INTO parts VALUES (?, ?)", (ordinal, json.dumps(records, default=str)))
            details = {
                **metadata, "parts": ordinal, "first": metadata["start"] or oldest, "last": metadata["end"] or newest,
            }
            store.execute("INSERT INTO plan VALUES (?, ?)", (str(user_id), json.dumps(details, default=str)))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return token, ordinal


def load_report_part(user_id, token, part, *, report_kind="broadcasts"):
    if not TOKEN_PATTERN.fullmatch(token) or part < 1:
        return None
    path = plan_directory() / f"{token}.sqlite"
    try:
        if path.stat().st_mtime < time.time() - PLAN_TTL:
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as store:
            result = store.execute("SELECT details FROM plan WHERE owner = ?", (str(user_id),)).fetchone()
            if not result:
                return None
            metadata = json.loads(result[0])
            if metadata.get("kind", "broadcasts") != report_kind or part > metadata["parts"]:
                return None
            row = store.execute(
                "SELECT records FROM parts WHERE ordinal = ?", (metadata["parts"] - part + 1,),
            ).fetchone()
            if not row:
                return None
            records = json.loads(row[0])
        os.utime(path, None)
        return metadata, records
    except (OSError, sqlite3.Error):
        return None
