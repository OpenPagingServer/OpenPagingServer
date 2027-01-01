

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from srv import developer_short_message


BASE_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = Path("/tmp/openpagingserver-runtime") if os.name != "nt" else (BASE_DIR / "runtime")
DB_PATH = RUNTIME_DIR / "active_broadcasts.sqlite3"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
LOCK_TIMEOUT_SECONDS = float(os.getenv("ACTIVE_BROADCAST_LOCK_TIMEOUT", "5"))
REMOVAL_DELIVERY_STATES = {"expired", "cancelled"}
QUEUED_DELIVERY_PREFIX = "sending:queued:"
GROUP_DELIVERY_PREFIX = "sending:groups:"
BROADCAST_END_RETENTION_SECONDS = 31 * 86400
TRANSIENT_RUNTIME_KINDS = {"livepage", "linein", "multicast_linein", "bell"}
MESSAGE_EXPIRATION_MESSAGE_ID_RE = re.compile(r"^\d+$")
IMMEDIATE_BROADCAST_RETENTION_SECONDS = max(
    1,
    int(os.getenv("IMMEDIATE_BROADCAST_RETENTION_SECONDS", "3600")),
)


def _message_expiration_is_immediate(value):
    return any(
        token.strip().lower() == "0m"
        for token in str(value or "").strip().split("|")
    )


def _message_expiration_trigger_targets(value):
    any_message = False
    message_ids = []
    seen = set()
    for token in str(value or "").strip().split("|"):
        token = token.strip()
        if not token.lower().startswith("msg="):
            continue
        for part in token[4:].replace(",", ".").split("."):
            part = part.strip()
            if not part:
                continue
            if part == "*":
                any_message = True
                continue
            if not MESSAGE_EXPIRATION_MESSAGE_ID_RE.fullmatch(part) or part in seen:
                continue
            seen.add(part)
            message_ids.append(part)
    return {"any_message": any_message, "message_ids": message_ids}


def _ensure_runtime_dir():
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"Unable to create active broadcast runtime directory '{RUNTIME_DIR}': {exc}") from exc
    if not os.access(RUNTIME_DIR, os.W_OK):
        raise OSError(f"Active broadcast runtime directory is not writable: {RUNTIME_DIR}")


@contextmanager
def _connect():
    _ensure_runtime_dir()
    conn = sqlite3.connect(str(DB_PATH), timeout=max(0.1, LOCK_TIMEOUT_SECONDS))
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(max(0.1, LOCK_TIMEOUT_SECONDS) * 1000)}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_broadcasts (
                id TEXT PRIMARY KEY,
                template_id TEXT,
                expires_rule TEXT,
                sender TEXT NOT NULL DEFAULT '',
                groups_value TEXT NOT NULL DEFAULT '',
                delivery TEXT NOT NULL DEFAULT 'pending',
                issued TEXT NOT NULL,
                expires TEXT,
                payload TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_broadcast_controls (
                id TEXT PRIMARY KEY,
                stop_requested INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_broadcast_receipts (
                broadcast_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                PRIMARY KEY (broadcast_id, user_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_broadcasts_pending "
            "ON active_broadcasts (delivery, issued)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_broadcasts_expires "
            "ON active_broadcasts (expires)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_broadcasts_template_id "
            "ON active_broadcasts (template_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_broadcast_receipts_broadcast_id "
            "ON active_broadcast_receipts (broadcast_id)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS broadcast_end_times (id TEXT PRIMARY KEY, ended_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_broadcast_end_times ON broadcast_end_times (ended_at)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS broadcast_expirations (id TEXT PRIMARY KEY, expired_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_broadcast_expirations_time ON broadcast_expirations (expired_at)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS file_archive_entries ("
            "entry_id TEXT PRIMARY KEY, broadcast_id TEXT NOT NULL, archive TEXT NOT NULL, "
            "created_at REAL NOT NULL, retry_at REAL NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_archive_entries_broadcast ON file_archive_entries (broadcast_id)"
        )
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _parse_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    for pattern in (DATE_FORMAT, "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def _stringify_datetime(value):
    if isinstance(value, datetime):
        return value.strftime(DATE_FORMAT)
    return value


def _normalize_record(record):
    data = dict(record or {})
    normalized = {}
    for key, value in data.items():
        normalized[str(key)] = _stringify_datetime(value)
    normalized["id"] = str(normalized.get("id") or "").strip()
    normalized["delivery"] = str(normalized.get("delivery") or "pending").strip() or "pending"
    normalized["sender"] = str(normalized.get("sender") or "").strip()
    normalized["groups"] = str(normalized.get("groups") or "").strip()
    normalized["issued"] = _stringify_datetime(normalized.get("issued")) or datetime.now().strftime(DATE_FORMAT)
    expires = _parse_datetime(normalized.get("expires"))
    normalized["expires"] = expires.strftime(DATE_FORMAT) if expires else None
    template_id = normalized.get("template_id")
    if template_id is not None and template_id != "":
        normalized["template_id"] = str(template_id)
    return normalized


def _matches_expires_rule(record, template_id):
    token = str(template_id).strip()
    if not token:
        return False
    targets = _message_expiration_trigger_targets(record.get("expires_rule"))
    return bool(targets["any_message"] or token in targets["message_ids"])


def _row_to_record(row, seen_user_ids=None):
    if row is None:
        return None
    payload = row["payload"] if "payload" in row.keys() else ""
    try:
        data = json.loads(payload) if payload else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["id"] = row["id"]
    data["template_id"] = row["template_id"]
    data["expires_rule"] = row["expires_rule"]
    data["sender"] = row["sender"]
    data["groups"] = row["groups_value"]
    data["delivery"] = row["delivery"]
    data["issued"] = row["issued"]
    data["expires"] = row["expires"]
    normalized = _normalize_record(data)
    normalized["seen_user_ids"] = list(seen_user_ids or [])
    return normalized


def _receipt_user_ids(conn, broadcast_ids):
    ids = [str(item).strip() for item in (broadcast_ids or []) if str(item).strip()]
    receipts = {broadcast_id: [] for broadcast_id in ids}
    if not ids:
        return receipts
    placeholders = ", ".join(["?"] * len(ids))
    rows = conn.execute(
        "SELECT broadcast_id, user_id FROM active_broadcast_receipts "
        f"WHERE broadcast_id IN ({placeholders}) ORDER BY seen_at ASC, user_id ASC",
        ids,
    ).fetchall()
    for row in rows:
        receipts.setdefault(row["broadcast_id"], []).append(row["user_id"])
    return receipts


def _remember_end_times(conn, ends):
    conn.executemany("INSERT OR IGNORE INTO broadcast_end_times (id, ended_at) VALUES (?, ?)", ends)


def _delete_ids(conn, broadcast_ids, scheduled_ends=None, *, expired=False):
    ids = [str(item).strip() for item in (broadcast_ids or []) if str(item).strip()]
    if not ids:
        return
    ids = list(dict.fromkeys([*ids, *_delivery_child_ids(conn, ids)]))
    placeholders = ", ".join(["?"] * len(ids))
    rows = conn.execute(
        "SELECT id, payload, json_extract(payload, '$.delivery_parent_id') AS parent_id "
        f"FROM active_broadcasts WHERE id IN ({placeholders})",
        ids,
    ).fetchall()
    scheduled_ends = scheduled_ends or {}
    now = datetime.now().timestamp()
    _remember_end_times(conn, [(row["id"], scheduled_ends.get(row["id"], now)) for row in rows])
    if expired:
        conn.executemany(
            "INSERT OR IGNORE INTO broadcast_expirations (id, expired_at) VALUES (?, ?)",
            [(row["id"], scheduled_ends.get(row["id"], scheduled_ends.get(row["parent_id"], now))) for row in rows],
        )
    else:
        conn.execute(f"DELETE FROM file_archive_entries WHERE broadcast_id IN ({placeholders})", ids)
    runtime_root = RUNTIME_DIR.resolve()
    for row in rows:
        payload = row["payload"] if isinstance(row, sqlite3.Row) else (row[0] if row else "")
        try:
            data = json.loads(payload or "{}")
        except (TypeError, ValueError):
            data = {}
        recording_raw = str((data or {}).get("runtime_recording") or "").strip()
        if not recording_raw:
            continue
        try:
            recording_path = Path(recording_raw).resolve()
            if recording_path.is_file() and (recording_path == runtime_root or runtime_root in recording_path.parents):
                recording_path.unlink()
        except OSError:
            pass
    placeholders = ", ".join(["?"] * len(ids))
    conn.execute(f"DELETE FROM active_broadcasts WHERE id IN ({placeholders})", ids)
    conn.execute(f"DELETE FROM active_broadcast_controls WHERE id IN ({placeholders})", ids)
    conn.execute(f"DELETE FROM active_broadcast_receipts WHERE broadcast_id IN ({placeholders})", ids)


def _prune_expired_records(conn):
    now = datetime.now()
    now_text = now.strftime(DATE_FORMAT)
    rows = conn.execute(
        "SELECT id, expires FROM active_broadcasts "
        "WHERE expires IS NOT NULL AND expires <> '' AND expires <= ?",
        (now_text,),
    ).fetchall()
    ends = {row["id"]: (_parse_datetime(row["expires"]) or now).timestamp() for row in rows}
    immediate_cutoff = now - timedelta(seconds=IMMEDIATE_BROADCAST_RETENTION_SECONDS)
    immediate_rows = conn.execute(
        "SELECT id, expires_rule, issued FROM active_broadcasts "
        "WHERE lower(trim(expires_rule)) = '0m'"
    ).fetchall()
    for row in immediate_rows:
        issued = _parse_datetime(row["issued"])
        if (
            row["id"] not in ends
            and _message_expiration_is_immediate(row["expires_rule"])
            and issued is not None
            and issued <= immediate_cutoff
        ):
            ends[row["id"]] = (issued + timedelta(seconds=IMMEDIATE_BROADCAST_RETENTION_SECONDS)).timestamp()
    if ends:
        _delete_ids(conn, ends, scheduled_ends=ends, expired=True)
    cutoff = now.timestamp() - BROADCAST_END_RETENTION_SECONDS
    oldest = conn.execute("SELECT MIN(ended_at) FROM broadcast_end_times").fetchone()[0]
    if oldest is not None and oldest < cutoff:
        conn.execute("DELETE FROM broadcast_end_times WHERE ended_at < ?", (cutoff,))
        conn.execute(
            "DELETE FROM file_archive_entries WHERE created_at < ? "
            "AND broadcast_id NOT IN (SELECT id FROM active_broadcasts) "
            "AND broadcast_id NOT IN (SELECT id FROM broadcast_expirations)",
            (cutoff,),
        )
        conn.execute(
            "DELETE FROM broadcast_expirations WHERE expired_at < ? "
            "AND id NOT IN (SELECT broadcast_id FROM file_archive_entries)",
            (cutoff,),
        )
    return list(ends)


def track_file_archive_entry(broadcast_id, entry_id, archive):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO file_archive_entries (entry_id, broadcast_id, archive, created_at) VALUES (?, ?, ?, ?)",
            (entry_id, broadcast_id, json.dumps(archive), datetime.now().timestamp()),
        )


def pending_file_archive_expirations():
    with _connect() as conn:
        return conn.execute(
            "SELECT entry_id, archive, expired_at FROM broadcast_expirations "
            "JOIN file_archive_entries ON broadcast_id = id "
            "WHERE retry_at <= ? ORDER BY expired_at LIMIT 100",
            (datetime.now().timestamp(),),
        ).fetchall()


def finish_file_archive_expiration(entry_id, *, retry=False):
    with _connect() as conn:
        if retry:
            conn.execute(
                "UPDATE file_archive_entries SET retry_at = ? WHERE entry_id = ?",
                (datetime.now().timestamp() + 30, entry_id),
            )
        else:
            conn.execute("DELETE FROM file_archive_entries WHERE entry_id = ?", (entry_id,))


def broadcast_line_states():
    with _connect() as conn:
        _prune_expired_records(conn)
        rows = conn.execute(
            "SELECT id, template_id, groups_value, delivery, "
            "json_extract(payload, '$.delivery_parent_id') AS parent_id "
            "FROM active_broadcasts WHERE delivery NOT IN ('failed', 'expired', 'cancelled') "
            "AND NOT EXISTS (SELECT 1 FROM broadcast_end_times e WHERE e.id = active_broadcasts.id)"
        ).fetchall()
    playing = {
        row["id"] for row in rows
        if row["delivery"] == "live" or row["delivery"].startswith("sending:playing:")
    }
    playing.update(row["parent_id"] for row in rows if row["parent_id"] and row["id"] in playing)
    return {
        row["id"]: (row["template_id"], row["groups_value"], row["id"] in playing)
        for row in rows
    }


def broadcast_widget_visibility(retention_seconds, broadcast_id=None):
    with _connect() as conn:
        _prune_expired_records(conn)
        active_sql = (
            "SELECT id, delivery, expires_rule, CASE WHEN delivery = 'stopped' THEN payload END AS stopped_payload "
            "FROM active_broadcasts WHERE delivery NOT IN ('failed', 'expired', 'cancelled') "
            "AND NOT EXISTS (SELECT 1 FROM broadcast_end_times e WHERE e.id = active_broadcasts.id)"
        )
        active_params = ()
        ended_sql = "SELECT id, ended_at FROM broadcast_end_times WHERE ended_at > ?"
        ended_params = (datetime.now().timestamp() - retention_seconds,)
        if broadcast_id is not None:
            active_sql += " AND id = ?"
            active_params = (broadcast_id,)
            ended_sql += " AND id = ?"
            ended_params += (broadcast_id,)
        visible = {}
        for row in conn.execute(active_sql, active_params):
            if row["delivery"] == "stopped":
                kind = json.loads(row["stopped_payload"]).get("runtime_kind")
                if kind in TRANSIENT_RUNTIME_KINDS or _message_expiration_is_immediate(row["expires_rule"]):
                    continue
            visible[row["id"]] = None
        if retention_seconds:
            visible.update((row["id"], row["ended_at"]) for row in conn.execute(ended_sql, ended_params))
        return visible


def put_active_broadcast(record):
    with _connect() as conn:
        return _put_active_broadcast(conn, record)


def _put_active_broadcast(conn, record):
    normalized = _normalize_record(record)
    if "shortmessage" in normalized:
        normalized["shortmessage"] = developer_short_message(normalized["shortmessage"])
    if not normalized["id"]:
        raise ValueError("Active broadcast record requires an id")
    payload = json.dumps(normalized, sort_keys=True)
    conn.execute(
        """
        INSERT OR REPLACE INTO active_broadcasts (
            id, template_id, expires_rule, sender, groups_value,
            delivery, issued, expires, payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            normalized["id"],
            normalized.get("template_id"),
            normalized.get("expires_rule"),
            normalized.get("sender", ""),
            normalized.get("groups", ""),
            normalized.get("delivery", "pending"),
            normalized.get("issued"),
            normalized.get("expires"),
            payload,
        ),
    )
    conn.execute("DELETE FROM active_broadcast_controls WHERE id = ?", (normalized["id"],))
    return normalized["id"]


def _delivery_child_ids(conn, parent_ids):
    placeholders = ", ".join("?" for _ in parent_ids)
    return [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM active_broadcasts "
            f"WHERE json_extract(payload, '$.delivery_parent_id') IN ({placeholders})",
            parent_ids,
        )
    ]


def stage_broadcast_delivery_groups(broadcast_id, stream_id, children):
    with _connect() as conn:
        _prune_expired_records(conn)
        cursor = conn.execute(
            "UPDATE active_broadcasts SET delivery = ?, "
            "payload = json_set(payload, '$.delivery_partitioned', 1) "
            "WHERE id = ? AND delivery = ?",
            (f"{GROUP_DELIVERY_PREFIX}{stream_id}", broadcast_id, f"{QUEUED_DELIVERY_PREFIX}{stream_id}"),
        )
        if not cursor.rowcount:
            return False
        for child in children:
            _put_active_broadcast(conn, child)
        return True


def broadcast_waiting_for_delivery(record):
    delivery = str(record.get("delivery") or "").strip().lower()
    return delivery in {"", "pending"} or delivery.startswith(QUEUED_DELIVERY_PREFIX)


def save_active_broadcast_recording(broadcast_id, path, sample_rate):
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE active_broadcasts SET payload = json_set(payload, "
            "'$.runtime_recording', ?, '$.runtime_recording_codec', 'wav', "
            "'$.runtime_recording_sample_rate', ?) WHERE id = ?",
            (path, sample_rate, broadcast_id),
        )
        return cursor.rowcount > 0


def fetch_active_broadcast(broadcast_id):
    wanted = str(broadcast_id or "").strip()
    if not wanted:
        return None
    with _connect() as conn:
        _prune_expired_records(conn)
        row = conn.execute(
            "SELECT id, template_id, expires_rule, sender, groups_value, delivery, issued, expires, payload "
            "FROM active_broadcasts WHERE id = ? LIMIT 1",
            (wanted,),
        ).fetchone()
        seen_user_ids = _receipt_user_ids(conn, [wanted]).get(wanted, [])
    return _row_to_record(row, seen_user_ids)


def list_active_broadcasts(limit=200):
    with _connect() as conn:
        _prune_expired_records(conn)
        rows = conn.execute(
            "SELECT id, template_id, expires_rule, sender, groups_value, delivery, issued, expires, payload "
            "FROM active_broadcasts ORDER BY issued DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        receipts = _receipt_user_ids(conn, [row["id"] for row in rows])
    return [
        _row_to_record(row, receipts.get(row["id"], []))
        for row in rows
        if row is not None
    ]


def claim_immediate_broadcast_for_user(broadcast_id, user_id):
    """Reserve one dashboard delivery for an immediate broadcast and user.

    Non-immediate broadcasts are deliberately unaffected and always return True.
    A failed dashboard send should release a successful reservation with
    ``release_immediate_broadcast_for_user``.
    """
    wanted = str(broadcast_id or "").strip()
    user = str(user_id if user_id is not None else "").strip()
    if not wanted or not user:
        return False
    with _connect() as conn:
        _prune_expired_records(conn)
        row = conn.execute(
            "SELECT expires_rule FROM active_broadcasts WHERE id = ? LIMIT 1",
            (wanted,),
        ).fetchone()
        if row is None:
            return False
        if not _message_expiration_is_immediate(row["expires_rule"]):
            return True
        cursor = conn.execute(
            "INSERT OR IGNORE INTO active_broadcast_receipts "
            "(broadcast_id, user_id, seen_at) VALUES (?, ?, ?)",
            (wanted, user, datetime.now().strftime(DATE_FORMAT)),
        )
    return cursor.rowcount > 0


def mark_immediate_broadcasts_seen(broadcast_ids, user_id):
    """Mark all existing immediate broadcasts in ``broadcast_ids`` seen by a user."""
    ids = []
    for broadcast_id in broadcast_ids or []:
        token = str(broadcast_id or "").strip()
        if token and token not in ids:
            ids.append(token)
    user = str(user_id if user_id is not None else "").strip()
    if not ids or not user:
        return []
    placeholders = ", ".join(["?"] * len(ids))
    seen_at = datetime.now().strftime(DATE_FORMAT)
    marked = []
    with _connect() as conn:
        _prune_expired_records(conn)
        rows = conn.execute(
            "SELECT id, expires_rule FROM active_broadcasts "
            f"WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        immediate_ids = {
            row["id"]
            for row in rows
            if _message_expiration_is_immediate(row["expires_rule"])
        }
        for broadcast_id in ids:
            if broadcast_id not in immediate_ids:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO active_broadcast_receipts "
                "(broadcast_id, user_id, seen_at) VALUES (?, ?, ?)",
                (broadcast_id, user, seen_at),
            )
            marked.append(broadcast_id)
    return marked


def release_immediate_broadcast_for_user(broadcast_id, user_id):
    wanted = str(broadcast_id or "").strip()
    user = str(user_id if user_id is not None else "").strip()
    if not wanted or not user:
        return False
    with _connect() as conn:
        cursor = conn.execute(
            "DELETE FROM active_broadcast_receipts WHERE broadcast_id = ? AND user_id = ?",
            (wanted, user),
        )
    return cursor.rowcount > 0


def list_pending_active_broadcast_ids(limit=20, exclude_sender="sendmsgd"):
    with _connect() as conn:
        _prune_expired_records(conn)
        rows = conn.execute(
            "SELECT id, template_id, expires_rule, sender, groups_value, delivery, issued, expires, payload "
            "FROM active_broadcasts "
            "WHERE delivery = '' OR delivery = 'pending' "
            "ORDER BY issued ASC",
        ).fetchall()
    pending_ids = []
    excluded_sender = str(exclude_sender or "").strip()
    wanted = max(0, int(limit))
    if wanted == 0:
        return pending_ids
    for row in rows:
        record = _row_to_record(row)
        if record is None:
            continue
        if excluded_sender and str(record.get("sender") or "").strip() == excluded_sender and not bool(record.get("monitor_child")):
            continue
        pending_ids.append(record["id"])
        if wanted and len(pending_ids) >= wanted:
            break
    return pending_ids


def claim_active_broadcast_delivery(broadcast_id, stream_id):
    wanted = str(broadcast_id or "").strip()
    if not wanted:
        return False
    with _connect() as conn:
        _prune_expired_records(conn)
        cursor = conn.execute(
            "UPDATE active_broadcasts SET delivery = ? "
            "WHERE id = ? AND (delivery = '' OR delivery = 'pending')",
            (f"{QUEUED_DELIVERY_PREFIX}{stream_id}", wanted),
        )
    return cursor.rowcount > 0


def mark_active_broadcast_delivery(broadcast_id, status):
    wanted = str(broadcast_id or "").strip()
    if not wanted:
        return False
    state = str(status or "").strip()
    with _connect() as conn:
        if state in REMOVAL_DELIVERY_STATES:
            exists = conn.execute("SELECT 1 FROM active_broadcasts WHERE id = ?", (wanted,)).fetchone()
            _delete_ids(conn, [wanted], expired=state == "expired")
            return exists is not None
        else:
            if state in {"failed", "stopped"}:
                row = conn.execute(
                    "SELECT id, template_id, expires_rule, sender, groups_value, delivery, issued, expires, payload "
                    "FROM active_broadcasts WHERE id = ?", (wanted,),
                ).fetchone()
                record = _row_to_record(row) or {}
                kind = record.get("runtime_kind")
                transient = (
                    kind in TRANSIENT_RUNTIME_KINDS
                    or (row is not None and row["delivery"] == "live")
                    or _message_expiration_is_immediate(record.get("expires_rule"))
                )
                if row is not None and (state == "failed" or transient):
                    _remember_end_times(conn, [(wanted, datetime.now().timestamp())])
            cursor = conn.execute(
                "UPDATE active_broadcasts SET delivery = ? WHERE id = ?",
                (state, wanted),
            )
    return cursor.rowcount > 0


def request_active_broadcast_stop(broadcast_id):
    wanted = str(broadcast_id or "").strip()
    if not wanted:
        return False
    now_text = datetime.now().strftime(DATE_FORMAT)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO active_broadcast_controls (id, stop_requested, updated_at)
            VALUES (?, 1, ?)
            ON CONFLICT(id) DO UPDATE SET stop_requested = 1, updated_at = excluded.updated_at
            """,
            (wanted, now_text),
        )
    return True


def clear_active_broadcast_stop_request(broadcast_id):
    wanted = str(broadcast_id or "").strip()
    if not wanted:
        return False
    with _connect() as conn:
        cursor = conn.execute("DELETE FROM active_broadcast_controls WHERE id = ?", (wanted,))
    return cursor.rowcount > 0


def active_broadcast_stop_requested(broadcast_id):
    wanted = str(broadcast_id or "").strip()
    if not wanted:
        return False
    with _connect() as conn:
        row = conn.execute(
            "SELECT stop_requested FROM active_broadcast_controls WHERE id = ? LIMIT 1",
            (wanted,),
        ).fetchone()
    return bool(row and int(row["stop_requested"] or 0))


def expire_active_broadcasts():
    with _connect() as conn:
        return _prune_expired_records(conn)


def expire_active_broadcasts_by_template_ids(template_ids, exclude_broadcast_ids=None):
    wanted = [str(template_id).strip() for template_id in (template_ids or []) if str(template_id).strip()]
    if not wanted:
        return []
    excluded = [str(broadcast_id).strip() for broadcast_id in (exclude_broadcast_ids or []) if str(broadcast_id).strip()]
    where_parts = [f"template_id IN ({', '.join(['?'] * len(wanted))})"]
    params = list(wanted)
    if excluded:
        where_parts.append(f"id NOT IN ({', '.join(['?'] * len(excluded))})")
        params.extend(excluded)
    where_sql = " AND ".join(where_parts)
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT id FROM active_broadcasts WHERE {where_sql}",
            params,
        ).fetchall()
        expired_ids = [row["id"] for row in rows]
        if expired_ids:
            _delete_ids(conn, expired_ids, expired=True)
    return expired_ids


def expire_active_broadcasts_triggered_by_template(template_id, exclude_broadcast_ids=None):
    token = str(template_id or "").strip()
    if not token:
        return []
    excluded = {str(broadcast_id).strip() for broadcast_id in (exclude_broadcast_ids or []) if str(broadcast_id).strip()}
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, template_id, expires_rule, sender, groups_value, delivery, issued, expires, payload "
            "FROM active_broadcasts WHERE expires_rule LIKE '%msg=%'",
        ).fetchall()
        expired_ids = []
        for row in rows:
            record = _row_to_record(row)
            if record and record["id"] not in excluded and _matches_expires_rule(record, token):
                expired_ids.append(record["id"])
        if expired_ids:
            _delete_ids(conn, expired_ids, expired=True)
    return expired_ids


def expire_active_broadcasts_any_message(exclude_broadcast_ids=None):
    excluded = {str(broadcast_id).strip() for broadcast_id in (exclude_broadcast_ids or []) if str(broadcast_id).strip()}
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, template_id, expires_rule, sender, groups_value, delivery, issued, expires, payload "
            "FROM active_broadcasts WHERE expires_rule LIKE '%msg=%'",
        ).fetchall()
        expired_ids = []
        for row in rows:
            record = _row_to_record(row)
            if not record or record["id"] in excluded:
                continue
            if _message_expiration_trigger_targets(record.get("expires_rule")).get("any_message"):
                expired_ids.append(record["id"])
        if expired_ids:
            _delete_ids(conn, expired_ids, expired=True)
    return expired_ids
