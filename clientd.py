import base64
import hashlib
import hmac
import json
import os
import logging
import queue
import socket
import sqlite3
import struct
import subprocess
import threading
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
from urllib.parse import parse_qs, urlparse

import pymysql
from dotenv import load_dotenv

from active_broadcast_store import broadcast_waiting_for_delivery, fetch_active_broadcast, list_active_broadcasts
from srv import is_admin_user
from srv.broadcast_engagement import broadcast_form, is_audio_only
from srv.email_verification import email_sign_in_allowed
from srv.notification_preferences import broadcast_allowed
from tts import decode_tts_token, iter_tts_ffmpeg_chunks, silence_duration, split_audio_entries


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")
DESKTOP_TOKEN_TTL_SECONDS = int(os.getenv("DESKTOP_TOKEN_TTL_SECONDS", "43200"))
DESKTOP_REFRESH_TOKEN_TTL_SECONDS = int(os.getenv("DESKTOP_REFRESH_TOKEN_TTL_SECONDS", "2592000"))
DESKTOP_CLIENT_HEADER = "x-ops-desktop-client"
DESKTOP_TOKEN_PREFIX = "user/"
DESKTOP_REFRESH_TOKEN_PREFIX = "refresh/"
GUEST_MEMBER_TOKEN = "guest"
GUEST_TOKEN_TTL_SECONDS = 315360000
DESKTOP_STREAM_CODEC = str(os.getenv("DESKTOP_STREAM_CODEC", "mulaw")).strip().lower()
RUNTIME_DIR = Path("/tmp/openpagingserver-runtime") if os.name != "nt" else (BASE_DIR / "runtime")
RUNTIME_DB_PATH = RUNTIME_DIR / "desktop_runtime.sqlite3"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
DESKTOP_CLIENT_STALE_SECONDS = int(os.getenv("DESKTOP_CLIENT_STALE_SECONDS", "45"))
CLIENTD_IPC_PORT = int(os.getenv("CLIENTD_IPC_PORT", "50011"))
DESKTOP_GROUP_CACHE_SECONDS = float(os.getenv("DESKTOP_GROUP_CACHE_SECONDS", "10"))
DESKTOP_TOUCH_INTERVAL_SECONDS = float(os.getenv("DESKTOP_TOUCH_INTERVAL_SECONDS", "5"))
CLIENTD_BROADCAST_LOOKUP_ATTEMPTS = max(1, int(os.getenv("CLIENTD_BROADCAST_LOOKUP_ATTEMPTS", "6")))
CLIENTD_BROADCAST_LOOKUP_DELAY_SECONDS = max(0.0, float(os.getenv("CLIENTD_BROADCAST_LOOKUP_DELAY_SECONDS", "0.05")))

connections = []
connections_lock = threading.Lock()
watcher_started = False
watcher_lock = threading.Lock()
ipc_started = False
ipc_lock = threading.Lock()
recent_broadcasts = {}
recent_broadcasts_lock = threading.Lock()
active_streams = {}
streams_lock = threading.RLock()
PCM_CODEC = "pcm_s16le_48k_stereo"
PCM_FALLBACK_QUEUE_FRAMES = 8
PCM_RETRY_SECONDS = 120
logger = logging.getLogger(__name__)
AUDIO_FRAME_PREFIX = b"A"
AUDIO_END_PREFIX = b"E"
group_cache = {}
group_cache_lock = threading.Lock()


def _ensure_runtime_dir():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)


def _runtime_now_text():
    return datetime.now().strftime(DATE_FORMAT)


def _runtime_cutoff(seconds):
    return (datetime.now() - timedelta(seconds=max(1, int(seconds)))).strftime(DATE_FORMAT)


@contextmanager
def _runtime_connect():
    _ensure_runtime_dir()
    with closing(sqlite3.connect(str(RUNTIME_DB_PATH), timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS desktop_clients (
                connection_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                last_seen TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_desktop_clients_user_id ON desktop_clients (user_id)")
        yield conn


def _prune_runtime(conn):
    conn.execute("DELETE FROM desktop_clients WHERE last_seen < ?", (_runtime_cutoff(DESKTOP_CLIENT_STALE_SECONDS),))


def new_connection_id():
    return uuid.uuid4().hex


def mark_connected(connection_id, user_id):
    cid = str(connection_id or "").strip()
    uid = str(user_id if user_id is not None else "").strip()
    if not cid or not uid:
        return
    with _runtime_connect() as conn:
        _prune_runtime(conn)
        conn.execute(
            "INSERT OR REPLACE INTO desktop_clients (connection_id, user_id, last_seen) VALUES (?, ?, ?)",
            (cid, uid, _runtime_now_text()),
        )


def touch_connected(connection_id):
    cid = str(connection_id or "").strip()
    if not cid:
        return
    with _runtime_connect() as conn:
        _prune_runtime(conn)
        conn.execute("UPDATE desktop_clients SET last_seen = ? WHERE connection_id = ?", (_runtime_now_text(), cid))


def mark_disconnected(connection_id):
    cid = str(connection_id or "").strip()
    if not cid:
        return
    with _runtime_connect() as conn:
        conn.execute("DELETE FROM desktop_clients WHERE connection_id = ?", (cid,))


def connected_user_ids():
    with _runtime_connect() as conn:
        _prune_runtime(conn)
        rows = conn.execute("SELECT DISTINCT user_id FROM desktop_clients").fetchall()
    return {str(row["user_id"] if row["user_id"] is not None else "").strip() for row in rows if str(row["user_id"] if row["user_id"] is not None else "").strip()}


def user_has_connected_client(user_id):
    return str(user_id if user_id is not None else "").strip() in connected_user_ids()


def db():
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=10,
        read_timeout=10,
        write_timeout=10,
    )


def desktop_secret():
    source = os.getenv("FLASK_SECRET_KEY") or hashlib.sha256((DB_PASS or "openpagingserver").encode()).hexdigest()
    return source.encode("utf-8")


def desktop_member_token(user_id):
    return f"{DESKTOP_TOKEN_PREFIX}{str(user_id).strip()}"


def is_desktop_member_token(value):
    return str(value or "").strip().startswith(DESKTOP_TOKEN_PREFIX)


def desktop_member_user_id(value):
    token = str(value or "").strip()
    if not token.startswith(DESKTOP_TOKEN_PREFIX):
        return ""
    user_id = token[len(DESKTOP_TOKEN_PREFIX):].strip()
    return user_id if user_id.isdigit() else ""


def member_token_for_user(user_id):
    key = str(user_id if user_id is not None else "").strip()
    if key in {"", GUEST_MEMBER_TOKEN}:
        return GUEST_MEMBER_TOKEN
    return desktop_member_token(key)


def guest_receiver_active():
    try:
        conn = db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM systemsettings WHERE parameter='guest_receiver_enabled' LIMIT 1")
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception:
        return False
    return str((row or {}).get("value") or "0").strip() == "1"


def parse_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.strptime(str(value).split(".", 1)[0], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def desktop_stream_settings(codec=None):
    normalized = str(codec or DESKTOP_STREAM_CODEC or "g722").strip().lower()
    if normalized == PCM_CODEC:
        return {"codec": PCM_CODEC, "sample_rate": 48000, "ffmpeg_format": "s16le", "frame_size": 3840}
    if normalized == "g722":
        return {"codec": "g722", "sample_rate": 16000, "ffmpeg_format": "g722", "frame_size": 160}
    return {"codec": "mulaw", "sample_rate": 8000, "ffmpeg_format": "mulaw", "frame_size": 160}


def normalize_color(value):
    token = str(value or "").strip().lstrip("#")
    if len(token) == 3:
        token = "".join(ch * 2 for ch in token)
    if len(token) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in token):
        return "#f57c00"
    return "#" + token.lower()


def _signed_token_payload(token, expected_kind=None):
    raw = str(token or "").strip()
    if "." not in raw:
        return None
    payload_b64, signature = raw.rsplit(".", 1)
    expected = hmac.new(desktop_secret(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    padding = "=" * (-len(payload_b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode((payload_b64 + padding).encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    if expected_kind is not None and str(payload.get("kind") or "") != str(expected_kind):
        return None
    if int(payload.get("exp") or 0) < int(time.time()):
        return None
    return payload


def _token_session_id(payload):
    value = str((payload or {}).get("sid") or (payload or {}).get("session_id") or "").strip()
    return value if value and len(value) <= 128 else ""


def _session_id_for_user(user, session_id=None):
    wanted = str(session_id or (user or {}).get("desktop_session_id") or (user or {}).get("session_id") or "").strip()
    return wanted if wanted and len(wanted) <= 128 else ""


def build_desktop_token(user, ttl_seconds=None, session_id=None):
    ttl = ttl_seconds if ttl_seconds is not None else DESKTOP_TOKEN_TTL_SECONDS
    expires_at = int(time.time()) + max(60, ttl)
    sid = _session_id_for_user(user, session_id)
    payload = {
        "user_id": str(user.get("id") if user.get("id") is not None else "").strip(),
        "username": str(user.get("username") or ""),
        "role": str(user.get("role") or ""),
        "exp": expires_at,
    }
    if sid:
        payload["sid"] = sid
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    signature = hmac.new(desktop_secret(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}", expires_at


def build_desktop_refresh_token(user, ttl_seconds=None, session_id=None):
    ttl = ttl_seconds if ttl_seconds is not None else DESKTOP_REFRESH_TOKEN_TTL_SECONDS
    expires_at = int(time.time()) + max(3600, ttl)
    sid = _session_id_for_user(user, session_id)
    payload = {
        "kind": DESKTOP_REFRESH_TOKEN_PREFIX.rstrip("/"),
        "user_id": str(user.get("id") if user.get("id") is not None else "").strip(),
        "username": str(user.get("username") or ""),
        "role": str(user.get("role") or ""),
        "exp": expires_at,
    }
    if sid:
        payload["sid"] = sid
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    signature = hmac.new(desktop_secret(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}", expires_at


def active_session_for_token(session_id, user_id):
    sid = str(session_id or "").strip()
    uid = str(user_id if user_id is not None else "").strip()
    if not sid or not uid.isdigit():
        return None
    try:
        conn = db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, user_id, session_type, auth_provider, last_seen_at, last_full_activity, expires_at, revoked_at
                    FROM user_sessions
                    WHERE session_id=%s AND user_id=%s AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > NOW())
                    LIMIT 1
                    """,
                    (sid, uid),
                )
                return cur.fetchone()
        finally:
            conn.close()
    except Exception:
        return None


def user_from_desktop_payload(payload):
    if str((payload or {}).get("role") or "") == "guest":
        if not guest_receiver_active():
            return None
        return {"id": GUEST_MEMBER_TOKEN, "username": "Guest", "role": "guest"}
    user_id = str((payload or {}).get("user_id") if (payload or {}).get("user_id") is not None else "").strip()
    if not user_id.isdigit():
        return None
    session_id = _token_session_id(payload)
    session_record = active_session_for_token(session_id, user_id)
    if not session_record:
        return None
    conn = db()
    try:
        with conn.cursor() as cur:
            fields = "id, username, role, email, accountexpire, loginsleft, auth_provider"
            try:
                cur.execute(f"SELECT {fields}, email_verified FROM users WHERE id=%s LIMIT 1", (user_id,))
            except pymysql.err.OperationalError as exc:
                if exc.args[0] != 1054:
                    raise
                cur.execute(f"SELECT {fields} FROM users WHERE id=%s LIMIT 1", (user_id,))
            user = cur.fetchone()
    finally:
        conn.close()
    if not user or not email_sign_in_allowed(user):
        return None
    expire_text = str(user.get("accountexpire") or "").strip()[:10]
    if (
        len(expire_text) == 10
        and expire_text.count("-") == 2
        and expire_text[:4].isdigit()
        and expire_text != "0000-00-00"
        and expire_text < datetime.now().strftime("%Y-%m-%d")
    ):
        return None
    user["desktop_session_id"] = session_id
    user["desktop_session_provider"] = session_record.get("auth_provider")
    return user


def verify_desktop_token(token):
    payload = _signed_token_payload(token)
    if not payload:
        return None
    return user_from_desktop_payload(payload)


def verify_desktop_refresh_token(token):
    payload = _signed_token_payload(token, DESKTOP_REFRESH_TOKEN_PREFIX.rstrip("/"))
    if not payload:
        return None
    return user_from_desktop_payload(payload)


def groups_for_user(user_id):
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, members FROM `groups` ORDER BY name ASC")
            rows = cur.fetchall()
    finally:
        conn.close()
    wanted = member_token_for_user(user_id)
    groups = []
    for row in rows:
        members = str(row.get("members") or "").replace(",", " ").split()
        if wanted in members:
            groups.append({"id": str(row.get("id") or ""), "name": str(row.get("name") or "")})
    return groups


def cached_groups_for_user(user_id, force=False):
    user_key = str(user_id if user_id is not None else "").strip()
    if not user_key:
        return []
    now = time.time()
    with group_cache_lock:
        cached = group_cache.get(user_key)
        if not force and cached and (now - float(cached.get("loaded_at") or 0)) < DESKTOP_GROUP_CACHE_SECONDS:
            return list(cached.get("groups") or [])
    groups = groups_for_user(user_key)
    with group_cache_lock:
        group_cache[user_key] = {"groups": list(groups), "loaded_at": now}
    return groups


def cached_group_ids_for_user(user_id, force=False):
    return {str(group.get("id") or "").strip() for group in cached_groups_for_user(user_id, force=force) if str(group.get("id") or "").strip()}


def broadcast_explicit_targets(broadcast):
    explicit = (broadcast or {}).get("explicit_targets")
    targets = []
    if isinstance(explicit, (list, tuple, set)):
        source = explicit
    else:
        source = str(explicit or "").replace(",", " ").split()
    for item in source:
        token = str(item or "").strip()
        if token:
            targets.append(token)
    return targets


def broadcast_seen_by_user(user_id, broadcast):
    if not any(
        token.strip().lower() == "0m"
        for token in str((broadcast or {}).get("expires_rule") or "").split("|")
    ):
        return False
    wanted = str(user_id if user_id is not None else "").strip()
    return bool(wanted) and wanted in {
        str(item if item is not None else "").strip()
        for item in (broadcast or {}).get("seen_user_ids") or []
    }


def user_in_broadcast(user_id, broadcast):
    if str((broadcast or {}).get("runtime_kind") or "").strip().lower() == "night_ringer":
        return False
    explicit = broadcast_explicit_targets(broadcast)
    if explicit:
        return member_token_for_user(user_id) in explicit
    target_groups = [part.strip() for part in str((broadcast or {}).get("groups") or "").split(".") if part.strip()]
    if not target_groups:
        return False
    if "0" in target_groups:
        return True
    allowed = cached_group_ids_for_user(user_id)
    return any(group_id in allowed for group_id in target_groups)


def user_in_groups(user_id, groups_value):
    target_groups = [part.strip() for part in str(groups_value or "").split(".") if part.strip()]
    if not target_groups:
        return False
    if "0" in target_groups:
        return True
    allowed = cached_group_ids_for_user(user_id)
    return any(group_id in allowed for group_id in target_groups)


def first_audio_name(broadcast):
    for token in str((broadcast or {}).get("audio") or "").split(":"):
        token = token.strip()
        if token:
            return token
    return ""


def desktop_notification_allowed(user_id, priority):
    if not str(user_id).isdecimal() or str(priority or "").strip().lower() == "emergency":
        return True
    try:
        with db() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT notification_preferences FROM users WHERE id=%s LIMIT 1", (user_id,))
            row = cursor.fetchone()
    except pymysql.MySQLError:
        row = None
    return broadcast_allowed((row or {}).get("notification_preferences"), priority, "desktop")


def desktop_payload_for_broadcast(user, broadcast, server_origin, groups=None):
    color = normalize_color((broadcast or {}).get("color"))
    audio_name = first_audio_name(broadcast)
    stream = desktop_stream_settings()
    form = broadcast_form(broadcast)
    return {
        "type": "broadcast",
        "broadcast_id": str(broadcast.get("id") or ""),
        "message_type": str(broadcast.get("type") or ""),
        "shortmessage": str(broadcast.get("shortmessage") or ""),
        "longmessage": str(broadcast.get("longmessage") or ""),
        "name": str(broadcast.get("name") or ""),
        "expires": str(broadcast.get("expires") or ""),
        "priority": str(broadcast.get("priority") or "Normal"),
        "desktop_notification": desktop_notification_allowed(user.get("id"), broadcast.get("priority")),
        "collect_responses": bool(form),
        "response_required": bool(form.get("required")),
        "audio_only": is_audio_only(broadcast),
        "has_image": bool(broadcast.get("image")),
        "has_font": bool(broadcast.get("font")),
        "color": color,
        "icon": str(broadcast.get("icon") or ""),
        "sender": str(broadcast.get("sender") or ""),
        "issued": str(broadcast.get("issued") or ""),
        "product_name": product_name(),
        "audio_url": "",
        "audio_mode": "websocket" if audio_name else "",
        "audio_codec": stream["codec"] if audio_name else "",
        "audio_sample_rate": stream["sample_rate"] if audio_name else 0,
        "has_audio": bool(audio_name),
        "groups": groups if groups is not None else groups_for_user(user.get("id")),
    }


def product_name():
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM systemsettings WHERE parameter='product_name' LIMIT 1")
            row = cur.fetchone()
    finally:
        conn.close()
    return str((row or {}).get("value") or "Open Paging Server")


def http_origin(headers):
    proto = str(headers.get("x-forwarded-proto") or headers.get("x-ops-forwarded-proto") or "http").split(",", 1)[0].strip() or "http"
    host = str(headers.get("x-forwarded-host") or headers.get("host") or "127.0.0.1").split(",", 1)[0].strip() or "127.0.0.1"
    return f"{proto}://{host}"


def recv_until(sock, marker, limit=65536):
    data = b""
    while marker not in data and len(data) < limit:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def websocket_accept_key(key):
    source = (key.strip() + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
    return base64.b64encode(hashlib.sha1(source).digest()).decode("ascii")


def encode_ws_frame(opcode, payload=b""):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def send_ws_frame(sock, opcode, payload=b""):
    sock.sendall(encode_ws_frame(opcode, payload))


def send_ws_json(sock, payload):
    send_ws_frame(sock, 0x1, json.dumps(payload, separators=(",", ":")))


def read_ws_frame(sock):
    header = recv_exact(sock, 2)
    if len(header) != 2:
        return None, b""
    first, second = header
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length in (126, 127):
        size = 2 if length == 126 else 8
        extended = recv_exact(sock, size)
        if len(extended) != size:
            return None, b""
        length = int.from_bytes(extended, "big")
    if not masked or length > 65536 or (opcode >= 8 and length > 125):
        return None, b""
    mask = recv_exact(sock, 4)
    payload = recv_exact(sock, length)
    if len(mask) != 4 or len(payload) != length:
        return None, b""
    return opcode, bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))


def parse_ws_request(request_bytes):
    text = request_bytes.decode("utf-8", errors="ignore")
    lines = text.split("\r\n")
    request_line = lines[0].split() if lines else []
    target = request_line[1] if len(request_line) >= 2 else "/"
    parsed = urlparse(target)
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    return parsed.path, parse_qs(parsed.query), headers


def _remember_broadcast(broadcast):
    broadcast_id = str((broadcast or {}).get("id") or "").strip()
    if not broadcast_id:
        return
    now = time.monotonic()
    with recent_broadcasts_lock:
        recent_broadcasts.pop(broadcast_id, None)
        recent_broadcasts[broadcast_id] = {"broadcast": broadcast, "seen_at": now}
        while recent_broadcasts:
            oldest = next(iter(recent_broadcasts))
            if len(recent_broadcasts) <= 4096 and recent_broadcasts[oldest]["seen_at"] >= now - 3600:
                break
            del recent_broadcasts[oldest]


def make_json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dict):
        return {str(key): make_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [make_json_safe(item) for item in value]
    return str(value)


def normalize_ipc_broadcast_payload(broadcast, fallback_id=""):
    if not isinstance(broadcast, dict):
        return None
    normalized = dict(broadcast)
    fallback = str(fallback_id or "").strip()
    broadcast_id = str(normalized.get("id") or "").strip() or fallback
    if not broadcast_id:
        return None
    normalized["id"] = broadcast_id
    _remember_broadcast(normalized)
    return normalized


def lookup_broadcast(broadcast_id):
    broadcast = fetch_active_broadcast(broadcast_id)
    if broadcast:
        _remember_broadcast(broadcast)
        return broadcast
    with recent_broadcasts_lock:
        remembered = recent_broadcasts.get(str(broadcast_id or "").strip()) or {}
    return remembered.get("broadcast")


def resolve_broadcast_for_dispatch(broadcast_id, provided=None):
    resolved = normalize_ipc_broadcast_payload(provided, broadcast_id)
    if resolved:
        return resolved
    token = str(broadcast_id or "").strip()
    if not token:
        return None
    for attempt in range(CLIENTD_BROADCAST_LOOKUP_ATTEMPTS):
        resolved = lookup_broadcast(token)
        if resolved:
            return resolved
        if attempt + 1 < CLIENTD_BROADCAST_LOOKUP_ATTEMPTS and CLIENTD_BROADCAST_LOOKUP_DELAY_SECONDS > 0:
            time.sleep(CLIENTD_BROADCAST_LOOKUP_DELAY_SECONDS)
    return None


def register_connection(connection):
    with connections_lock:
        connections.append(connection)
    maybe_touch_connected(connection)


def unregister_connection(connection):
    with connections_lock:
        if connection in connections:
            connections.remove(connection)
    try:
        mark_disconnected(connection.connection_id)
    except (OSError, sqlite3.Error):
        logger.debug("Could not remove desktop presence", exc_info=True)


def connection_group_ids(connection, force=False):
    now = time.time()
    if (
        force
        or not connection.groups_loaded_at
        or (now - float(getattr(connection, "groups_loaded_at", 0.0) or 0.0)) >= DESKTOP_GROUP_CACHE_SECONDS
    ):
        groups = cached_groups_for_user(connection.user.get("id"), force=force)
        connection.groups_cache = list(groups)
        connection.group_ids_cache = {str(group.get("id") or "").strip() for group in groups if str(group.get("id") or "").strip()}
        connection.groups_loaded_at = now
    return connection.group_ids_cache


def connection_in_groups(connection, groups_value):
    target_groups = [part.strip() for part in str(groups_value or "").split(".") if part.strip()]
    if not target_groups:
        return False
    if "0" in target_groups:
        return True
    allowed = connection_group_ids(connection)
    return any(group_id in allowed for group_id in target_groups)


def connection_in_broadcast(connection, broadcast):
    explicit = broadcast_explicit_targets(broadcast)
    if explicit:
        wanted = desktop_member_token(connection.user.get("id"))
        return wanted in explicit
    target_groups = [part.strip() for part in str((broadcast or {}).get("groups") or "").split(".") if part.strip()]
    if not target_groups:
        return False
    if "0" in target_groups:
        return True
    allowed = connection_group_ids(connection)
    return any(group_id in allowed for group_id in target_groups)


def maybe_touch_connected(connection, now=None):
    now = time.time() if now is None else now
    last_touch = float(getattr(connection, "last_runtime_touch", 0.0) or 0.0)
    if (now - last_touch) < DESKTOP_TOUCH_INTERVAL_SECONDS:
        return
    try:
        if last_touch:
            touch_connected(connection.connection_id)
        else:
            mark_connected(connection.connection_id, connection.user.get("id"))
    except (OSError, sqlite3.Error):
        connection.last_runtime_touch = 0.0
        logger.debug("Could not update desktop presence", exc_info=True)
    else:
        connection.last_runtime_touch = now


def send_binary_packet(sock, packet_type, broadcast_id, payload=b""):
    token = str(broadcast_id or "").encode("ascii", errors="ignore")[:32].ljust(32, b" ")
    send_ws_frame(sock, 0x2, packet_type + token + (payload or b""))


def rtp_stream_message(broadcast_id, command, codec, sample_rate, stream_kind):
    return {
        "type": "rtp_stream",
        "command": str(command or "").strip().lower(),
        "broadcast_id": str(broadcast_id or "").strip(),
        "stream_kind": str(stream_kind or "broadcast").strip().lower(),
        "audio_mode": "websocket",
        "audio_codec": str(codec or "mulaw").strip().lower(),
        "audio_sample_rate": int(sample_rate or 8000),
    }


def send_rtp_stream_command(sock, broadcast_id, command, codec="mulaw", sample_rate=8000, stream_kind="broadcast"):
    send_ws_json(sock, rtp_stream_message(broadcast_id, command, codec, sample_rate, stream_kind))


def clientd_ipc_send(payload):
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
    with socket.create_connection(("127.0.0.1", CLIENTD_IPC_PORT), timeout=2) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(encoded)
        response = sock.recv(4096)
    try:
        return json.loads(response.decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "invalid clientd ipc response"}


def recv_line(sock, limit=65536):
    data = b""
    while b"\n" not in data and len(data) < limit:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    line, _, _rest = data.partition(b"\n")
    return line


def open_clientd_stream(payload):
    sock = socket.create_connection(("127.0.0.1", CLIENTD_IPC_PORT), timeout=5)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")
        response = recv_line(sock)
        parsed = json.loads(response.decode("utf-8") or "{}")
        if parsed.get("ok"):
            sock.settimeout(1)
            return sock, parsed
    except Exception:
        sock.close()
        raise
    sock.close()
    return None, parsed


def send_stream_frame(sock, frame):
    payload = frame or b""
    sock.sendall(struct.pack("!H", len(payload)) + payload)


def start_desktop_broadcast_stream(broadcast_id, codec="mulaw", sample_rate=8000, broadcast=None):
    normalized_broadcast = normalize_ipc_broadcast_payload(make_json_safe(broadcast), fallback_id=broadcast_id)
    return open_clientd_stream(
        {
            "action": "stream_broadcast",
            "broadcast_id": str(broadcast_id or "").strip(),
            "codec": str(codec or "mulaw").strip().lower(),
            "sample_rate": int(sample_rate or 8000),
            "broadcast": normalized_broadcast,
        }
    )


def start_desktop_livepage(stream_id, groups_value, sender="", codec="mulaw", sample_rate=8000):
    return open_clientd_stream(
        {
            "action": "stream_livepage",
            "stream_id": str(stream_id or "").strip(),
            "groups": str(groups_value or "").strip(),
            "sender": str(sender or ""),
            "codec": str(codec or "mulaw").strip().lower(),
            "sample_rate": int(sample_rate or 8000),
        }
    )


def desktop_livepage_payload(connection, stream_id, groups_value, sender="", codec="mulaw", sample_rate=8000):
    codec = str(codec or "mulaw").strip().lower()
    sample_rate = int(sample_rate or 8000)
    return {
        "type": "broadcast",
        "broadcast_id": str(stream_id or ""),
        "message_type": "Page",
        "shortmessage": "",
        "longmessage": "",
        "priority": "Normal",
        "color": "#1976d2",
        "sender": str(sender or "Live Page"),
        "issued": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "product_name": product_name(),
        "audio_url": "",
        "audio_mode": "websocket",
        "audio_codec": codec,
        "audio_sample_rate": sample_rate,
        "has_audio": True,
        "groups": list(connection.groups_cache),
    }


class DesktopStream:
    def __init__(self, stream_id, codec, sample_rate, *, broadcast=None, groups="", sender=""):
        self.id = stream_id
        self.codec = str(codec).strip().lower()
        self.sample_rate = int(sample_rate)
        self.broadcast = broadcast
        self.groups = groups
        self.sender = sender
        self.recipients = {}
        self.lock = threading.Lock()
        self.finished = False
        self.kind = "broadcast" if broadcast is not None else "livepage"

    def targets(self, connection):
        if self.broadcast is None:
            return connection_in_groups(connection, self.groups)
        return connection_in_broadcast(connection, self.broadcast)

    def attach(self, connection):
        if connection.closed.is_set() or not self.targets(connection):
            return
        user = connection.user
        if self.broadcast is None:
            payload = desktop_livepage_payload(connection, self.id, self.groups, self.sender)
        else:
            if self.id not in connection.resume_streams and broadcast_seen_by_user(user.get("id"), self.broadcast):
                return
            payload = desktop_payload_for_broadcast(user, self.broadcast, connection.server_origin, list(connection.groups_cache))
        fallback = self.codec == PCM_CODEC and (
            not connection.supports_pcm or time.monotonic() < connection.pcm_retry_at
        )
        codec, rate = ("mulaw", 8000) if fallback else (self.codec, self.sample_rate)
        payload.update(audio_mode="websocket", audio_codec=codec, audio_sample_rate=rate, has_audio=True)
        with self.lock:
            if self.finished or connection in self.recipients or connection.closed.is_set():
                return
            try:
                with connection.send_lock:
                    send_ws_json(connection, payload)
                    send_rtp_stream_command(connection, self.id, "start", codec=codec, sample_rate=rate, stream_kind=self.kind)
                    connection.remember_sent(self.id)
                self.recipients[connection] = fallback
            except OSError:
                connection.abort()

    def detach(self, connection):
        with self.lock:
            self.recipients.pop(connection, None)

    def revalidate(self, connection):
        with self.lock:
            if connection not in self.recipients:
                return
        if self.targets(connection):
            return
        with self.lock:
            if self.recipients.pop(connection, None) is not None:
                self.send_end(connection)

    def send_end(self, connection):
        try:
            with connection.send_lock:
                send_rtp_stream_command(connection, self.id, "end", stream_kind=self.kind)
                send_binary_packet(connection, AUDIO_END_PREFIX, self.id)
            return True
        except OSError:
            connection.abort()
            return False

    def frame(self, data):
        with self.lock:
            legacy = None
            count = 0
            for connection, fallback in list(self.recipients.items()):
                if connection.closed.is_set():
                    self.recipients.pop(connection, None)
                    continue
                try:
                    if (
                        self.codec == PCM_CODEC and not fallback and connection.adaptive_audio
                        and connection.outgoing.qsize() >= PCM_FALLBACK_QUEUE_FRAMES
                    ):
                        with connection.send_lock:
                            connection.downgrade_queued_pcm(self.id, self.kind)
                        connection.pcm_retry_at = time.monotonic() + PCM_RETRY_SECONDS
                        self.recipients[connection] = fallback = True
                        logger.info("Switched desktop stream %s to G.711 after audio backpressure", self.id)
                    if fallback and legacy is None:
                        from endpoints import endpoint_pcm_to_ulaw

                        legacy = endpoint_pcm_to_ulaw(data)
                    send_binary_packet(connection, AUDIO_FRAME_PREFIX, self.id, legacy if fallback else data)
                    count += 1
                except OSError:
                    connection.abort()
                    self.recipients.pop(connection, None)
            return count

    def finish(self):
        with self.lock:
            self.finished = True
            count = sum(self.send_end(connection) for connection in self.recipients)
            self.recipients.clear()
            return count


def begin_desktop_stream(stream):
    with streams_lock:
        old = active_streams.get(stream.id)
        if old:
            raise ValueError(f"Desktop stream already active: {stream.id}")
        active_streams[stream.id] = stream
        with connections_lock:
            recipients = list(connections)
    for connection in recipients:
        try:
            stream.attach(connection)
        except Exception:
            logger.exception("Unable to prepare desktop stream %s for a receiver", stream.id)
    with stream.lock:
        return len(stream.recipients)


def desktop_stream_frame(stream_id, frame):
    with streams_lock:
        stream = active_streams.get(stream_id)
    return stream.frame(frame) if stream else 0


def end_desktop_stream(stream_id):
    with streams_lock:
        stream = active_streams.pop(stream_id, None)
    return stream.finish() if stream else 0


def ffmpeg_stream_frames(source_args, codec):
    settings = desktop_stream_settings(codec)
    process = subprocess.Popen(
        [
            "ffmpeg",
            "-v",
            "quiet",
            *source_args,
            "-ar",
            str(settings["sample_rate"]),
            "-ac",
            "2" if settings["codec"] == PCM_CODEC else "1",
            "-f",
            settings["ffmpeg_format"],
            "-flush_packets",
            "1",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        while True:
            chunk = process.stdout.read(settings["frame_size"])
            if not chunk:
                break
            yield chunk.ljust(settings["frame_size"], b"\x00")
    finally:
        if process.stdout is not None:
            process.stdout.close()
        process.wait()


def desktop_audio_frames(audio_files_str, codec=None):
    from endpoints import is_8k_ulaw, resolve_audio_file

    settings = desktop_stream_settings(codec)
    frame_size = settings["frame_size"]
    stream_codec = settings["codec"]
    frame_ms = 1000 * frame_size / settings["sample_rate"] if stream_codec == "mulaw" else None
    for audio_file in split_audio_entries(audio_files_str):
        if not audio_file:
            continue
        silence = silence_duration(audio_file, frame_ms=frame_ms)
        if silence is not None:
            if stream_codec == "mulaw":
                for _ in range(silence):
                    yield b"\xff" * frame_size
            else:
                yield from ffmpeg_stream_frames(
                    ["-f", "lavfi", "-i", f"anullsrc=r={settings['sample_rate']}:cl=mono", "-t", str(silence)],
                    stream_codec,
                )
            continue
        tts_payload = decode_tts_token(audio_file)
        if tts_payload:
            yield from iter_tts_ffmpeg_chunks(
                tts_payload,
                [
                    "-ar",
                    str(settings["sample_rate"]),
                    "-ac",
                    "1",
                    "-f",
                    settings["ffmpeg_format"],
                    "-flush_packets",
                    "1",
                    "pipe:1",
                ],
                chunk_size=frame_size,
                pad_byte=b"\xff" if stream_codec == "mulaw" else b"\x00",
            )
            continue
        file_path = resolve_audio_file(audio_file)
        if not file_path:
            continue
        if stream_codec == "mulaw" and is_8k_ulaw(file_path):
            with open(file_path, "rb") as handle:
                while True:
                    chunk = handle.read(frame_size)
                    if not chunk:
                        break
                    yield chunk.ljust(frame_size, b"\xff")
            continue
        yield from ffmpeg_stream_frames(["-i", file_path], stream_codec)


def dispatch_broadcast_start(broadcast_id, codec="mulaw", sample_rate=8000, broadcast=None):
    broadcast = resolve_broadcast_for_dispatch(broadcast_id, broadcast)
    if not broadcast:
        return 0
    return begin_desktop_stream(DesktopStream(str(broadcast_id).strip(), codec, sample_rate, broadcast=broadcast))


def dispatch_broadcast_frame(broadcast_id, frame):
    return desktop_stream_frame(broadcast_id, frame)


def dispatch_broadcast_end(broadcast_id):
    return end_desktop_stream(broadcast_id)


def recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            return data
        data += chunk
    return data


def handle_streaming_ipc(conn, payload):
    action = str((payload or {}).get("action") or "").strip().lower()
    codec = payload.get("codec") or "mulaw"
    sample_rate = payload.get("sample_rate") or 8000
    if action == "stream_broadcast":
        stream_id = str(payload.get("broadcast_id") or "").strip()
        matched = dispatch_broadcast_start(stream_id, codec, sample_rate, broadcast=payload.get("broadcast"))
    else:
        stream_id = str(payload.get("stream_id") or "").strip()
        matched = begin_desktop_stream(DesktopStream(
            stream_id, codec, sample_rate,
            groups=str(payload.get("groups") or "").strip(),
            sender=payload.get("sender") or "Live Page",
        ))
    try:
        conn.sendall(json.dumps({"ok": True, "matched": matched}, separators=(",", ":")).encode("utf-8") + b"\n")
        while True:
            header = recv_exact(conn, 2)
            if len(header) != 2:
                break
            frame_len = struct.unpack("!H", header)[0]
            frame = recv_exact(conn, frame_len)
            if len(frame) != frame_len:
                break
            if frame:
                desktop_stream_frame(stream_id, frame)
    finally:
        end_desktop_stream(stream_id)


def handle_clientd_ipc_payload(payload):
    action = str((payload or {}).get("action") or "").strip().lower()
    if action == "start_broadcast":
        return {
            "ok": True,
            "matched": dispatch_broadcast_start(
                payload.get("broadcast_id"),
                payload.get("codec") or "mulaw",
                payload.get("sample_rate") or 8000,
            ),
        }
    if action == "broadcast_frame":
        frame = base64.b64decode(str(payload.get("frame_b64") or "").encode("ascii")) if payload.get("frame_b64") else b""
        return {"ok": True, "matched": dispatch_broadcast_frame(payload.get("broadcast_id"), frame)}
    if action == "end_broadcast":
        return {"ok": True, "matched": dispatch_broadcast_end(payload.get("broadcast_id"))}
    return {"ok": False, "error": f"unknown action: {action}"}


def _handle_clientd_ipc_conn(conn):
    try:
        request = recv_until(conn, b"\n", limit=1024 * 1024)
        payload = json.loads(request.decode("utf-8").strip() or "{}")
        action = str((payload or {}).get("action") or "").strip().lower()
        if action in {"stream_broadcast", "stream_livepage"}:
            handle_streaming_ipc(conn, payload)
            return
        response = handle_clientd_ipc_payload(payload)
        conn.sendall(json.dumps(response, separators=(",", ":")).encode("utf-8"))
    except Exception as exc:
        try:
            conn.sendall(json.dumps({"ok": False, "error": str(exc)}, separators=(",", ":")).encode("utf-8"))
        except OSError:
            pass
    finally:
        conn.close()


def clientd_ipc_loop():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", CLIENTD_IPC_PORT))
    server.listen(20)
    while True:
        try:
            conn, _addr = server.accept()
        except OSError:
            break
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=_handle_clientd_ipc_conn, args=(conn,), daemon=True).start()


def broadcast_watcher_loop():
    while True:
        try:
            snapshots = list_active_broadcasts(limit=200)
            now = time.time()
            with connections_lock:
                current_connections = list(connections)
            for broadcast in snapshots:
                if broadcast.get("delivery_partitioned") or broadcast_waiting_for_delivery(broadcast):
                    continue
                _remember_broadcast(broadcast)
                broadcast_id = str(broadcast.get("id") or "")
                if not broadcast_id:
                    continue
                if str(broadcast.get("runtime_kind") or "").strip().lower() == "livepage":
                    continue
                issued_at = parse_datetime(broadcast.get("issued"))
                if issued_at and (datetime.now() - issued_at) > timedelta(days=1):
                    continue
                for connection in current_connections:
                    if connection.closed.is_set():
                        continue
                    if broadcast_id in connection.sent_ids:
                        continue
                    late = bool(issued_at and issued_at < connection.connected_at)
                    if not user_in_broadcast(connection.user.get("id"), broadcast):
                        continue
                    if broadcast_seen_by_user(connection.user.get("id"), broadcast):
                        continue
                    try:
                        payload = desktop_payload_for_broadcast(connection.user, broadcast, connection.server_origin)
                        if payload.get("has_audio"):
                            if not late:
                                continue
                            payload["audio_mode"] = ""
                            payload["audio_codec"] = ""
                            payload["audio_sample_rate"] = 0
                        if late:
                            payload["late"] = True
                        with connection.send_lock:
                            if broadcast_id in connection.sent_ids:
                                continue
                            send_ws_json(connection, payload)
                            connection.remember_sent(broadcast_id)
                    except OSError:
                        connection.abort()
            time.sleep(0.15)
        except Exception:
            time.sleep(0.25)


def ensure_watcher_started():
    global watcher_started
    with watcher_lock:
        if watcher_started:
            return
        threading.Thread(target=broadcast_watcher_loop, daemon=True).start()
        watcher_started = True


def ensure_clientd_ipc_started():
    global ipc_started
    with ipc_lock:
        if ipc_started:
            return
        threading.Thread(target=clientd_ipc_loop, daemon=True).start()
        ipc_started = True


class DesktopConnection:
    def __init__(self, sock, user, server_origin, supports_pcm=False, adaptive_audio=False):
        self.sock = sock
        self.user = user
        self.server_origin = server_origin
        self.connection_id = new_connection_id()
        self.sent_ids = {}
        self.supports_pcm = supports_pcm
        self.adaptive_audio = adaptive_audio
        self.resume_streams = set()
        self.pcm_retry_at = 0.0
        self.outgoing = queue.Queue(maxsize=64)
        self.closed = threading.Event()
        self.last_activity = time.time()
        self.last_runtime_touch = 0.0
        self.connected_at = datetime.now()
        self.send_lock = threading.Lock()
        self.groups_cache = []
        self.group_ids_cache = set()
        self.groups_loaded_at = 0.0


    def remember_sent(self, broadcast_id):
        self.sent_ids[broadcast_id] = None
        if len(self.sent_ids) > 8192:
            del self.sent_ids[next(iter(self.sent_ids))]

    def sendall(self, data):
        if self.closed.is_set():
            raise OSError("Desktop WebSocket closed")
        try:
            self.outgoing.put_nowait(data)
        except queue.Full as exc:
            logger.warning("Closing desktop receiver with a full audio queue")
            raise OSError("Desktop WebSocket write queue full") from exc

    def downgrade_queued_pcm(self, stream_id, stream_kind):
        from endpoints import endpoint_pcm_to_ulaw

        token = str(stream_id).encode("ascii", errors="ignore")[:32].ljust(32, b" ")
        audio_prefix = AUDIO_FRAME_PREFIX + token
        prefix = encode_ws_frame(0x2, audio_prefix + bytes(3840))[:-3840]
        metadata = rtp_stream_message(stream_id, "start", "mulaw", 8000, stream_kind)
        control = encode_ws_frame(0x1, json.dumps(metadata, separators=(",", ":")))
        pending = self.outgoing
        with pending.mutex:
            if self.closed.is_set() or len(pending.queue) >= pending.maxsize:
                raise OSError("Desktop WebSocket cannot queue the codec change")
            replacement = []
            announced = False
            for data in pending.queue:
                if data is not None and data.startswith(prefix):
                    if not announced:
                        replacement.append(control)
                        announced = True
                    data = encode_ws_frame(0x2, audio_prefix + endpoint_pcm_to_ulaw(data[len(prefix):]))
                replacement.append(data)
            if not announced:
                replacement.append(control)
            pending.queue.clear()
            pending.queue.extend(replacement)
            pending.unfinished_tasks += 1
            pending.not_empty.notify()

    def abort(self):
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            self.outgoing.put_nowait(None)
        except queue.Full:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def write_loop(self):
        try:
            next_ping = time.monotonic() + 10
            while not self.closed.is_set():
                wait = next_ping - time.monotonic()
                if wait <= 0:
                    send_ws_frame(self.sock, 0x9)
                    next_ping = time.monotonic() + 10
                    continue
                try:
                    data = self.outgoing.get(timeout=wait)
                except queue.Empty:
                    continue
                try:
                    if data is None:
                        break
                    self.sock.sendall(data)
                finally:
                    self.outgoing.task_done()
        except OSError:
            self.abort()


def stream_system_status(conn, token, user):
    from srv.system_status import SYSTEM_STATUS_INTERVAL, latest_system_status

    conn.settimeout(SYSTEM_STATUS_INTERVAL)
    pending = getattr(conn, "pending", lambda: 0)
    with DefaultSelector() as selector:
        selector.register(conn, EVENT_READ)
        while True:
            if not is_admin_user(user):
                send_ws_frame(conn, 0x8, struct.pack("!H", 1008))
                return
            send_ws_json(conn, {"type": "system_status", "metrics": latest_system_status()})
            deadline = time.monotonic() + SYSTEM_STATUS_INTERVAL
            while (remaining := deadline - time.monotonic()) > 0:
                if not pending() and not selector.select(remaining):
                    break
                opcode, payload = read_ws_frame(conn)
                if opcode is None or opcode == 0x8:
                    if opcode == 0x8:
                        send_ws_frame(conn, 0x8, payload)
                    return
                if opcode == 0x9:
                    send_ws_frame(conn, 0xA, payload)
            user = verify_desktop_token(token)


def handle_desktop_websocket_client(conn, addr, request=None):
    desktop_conn = None
    try:
        request = request if request is not None else recv_until(conn, b"\r\n\r\n")
        path, query, headers = parse_ws_request(request)
        if path != "/desktop/ws":
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
            return
        key = headers.get("sec-websocket-key", "")
        auth_value = headers.get("authorization", "")
        token = auth_value.split(" ", 1)[1].strip() if auth_value.lower().startswith("bearer ") else ""
        if not token:
            token = str((query.get("token") or [""])[0]).strip()
        user = verify_desktop_token(token)
        if not key or not user:
            conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nConnection: close\r\n\r\n")
            return
        system_status = query.get("channel") == ["system-status"]
        if system_status and not is_admin_user(user):
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            return
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {websocket_accept_key(key)}\r\n\r\n"
        )
        conn.sendall(response.encode("ascii"))
        if system_status:
            stream_system_status(conn, token, user)
            return
        ensure_watcher_started()
        ensure_clientd_ipc_started()
        supports_pcm = PCM_CODEC in (query.get("audio_codec") or [])
        adaptive_audio = "1" in (query.get("adaptive_audio") or [])
        desktop_conn = DesktopConnection(conn, user, http_origin(headers), supports_pcm, adaptive_audio)
        if adaptive_audio:
            desktop_conn.resume_streams = {
                bid for bid in (query.get("resume") or [])[:32] if 0 < len(bid) <= 32 and bid.isascii()
            }
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if adaptive_audio and supports_pcm:
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024)
            except OSError:
                pass
        conn.settimeout(60)
        connection_group_ids(desktop_conn, force=True)
        send_ws_json(
            desktop_conn,
            {
                "type": "ready",
                "user": {"id": user.get("id"), "username": user.get("username"), "role": user.get("role")},
                "product_name": product_name(),
                "groups": list(desktop_conn.groups_cache),
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        threading.Thread(target=desktop_conn.write_loop, daemon=True).start()
        register_connection(desktop_conn)
        with streams_lock:
            streams = list(active_streams.values())
        for stream in streams:
            stream.attach(desktop_conn)
        if adaptive_audio:
            send_ws_json(desktop_conn, {"type": "stream_sync"})
        last_check = time.monotonic()
        while not desktop_conn.closed.is_set():
            opcode, payload = read_ws_frame(conn)
            if opcode is None or opcode == 0x8:
                break
            desktop_conn.last_activity = time.time()
            maybe_touch_connected(desktop_conn)
            now = time.monotonic()
            if now - last_check >= DESKTOP_GROUP_CACHE_SECONDS:
                last_check = now
                with streams_lock:
                    streams = list(active_streams.values())
                for stream in streams:
                    stream.revalidate(desktop_conn)
            if opcode == 0x9:
                send_ws_frame(desktop_conn, 0xA, payload)
                continue
            if opcode == 0xA and user.get("desktop_session_provider") in {"chrome_verified_access", "kerberos"}:
                if not active_session_for_token(user["desktop_session_id"], user["id"]):
                    break
            if opcode == 0x1:
                try:
                    message = json.loads(payload.decode("utf-8"))
                except Exception:
                    message = {}
                if message.get("type") == "ping":
                    if user.get("desktop_session_provider") in {"chrome_verified_access", "kerberos"} and not active_session_for_token(
                        user["desktop_session_id"], user["id"]
                    ):
                        break
                    send_ws_json(desktop_conn, {"type": "pong", "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    except Exception:
        pass
    finally:
        if desktop_conn is not None:
            desktop_conn.abort()
            unregister_connection(desktop_conn)
            with streams_lock:
                streams = list(active_streams.values())
            for stream in streams:
                stream.detach(desktop_conn)
        try:
            conn.close()
        except Exception:
            pass
