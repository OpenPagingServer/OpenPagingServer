import hashlib
import json
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, request

import endpoints
from group_features import apply_all_recipients_policy
from broadcasts import (
    image_web_url,
    normalize_message_expiration_value,
    public_message_values,
    create_custom_broadcast,
    expire_any_message_rule_broadcasts,
    expire_message_rule_broadcasts,
    parse_vendor_specific,
    safe_module_key,
    serialize_vendor_specific,
)
from srv import cap, cap_inbound
from srv.web.app import (
    create_broadcast,
    db,
    ensure_api_token_schema,
    ensure_identity_access_schema,
    ensure_message_vendor_schema,
    can_access_page,
    can_create_messages,
    can_delete_messages,
    can_edit_messages,
    can_manage_broadcasts,
    can_manage_groups,
    can_manage_messages,
    can_send_messages,
    accessible_group_ids_for_user,
    accessible_message_ids_for_user,
    delete_message_access_records,
    demo_mode_enabled,
    execute,
    filter_group_rows_for_user,
    filter_message_rows_for_user,
    asset_filename,
    asset_path,
    next_message_id,
    query_all,
    query_one,
    table_columns,
    user_can_access_asset,
    user_can_access_group,
    user_can_access_message,
    verify_api_token_value,
)
from srv.broadcast_engagement import normalize_form
from srv.web.font_support import normalize_message_font
from srv.web.pages.messages.form_common import message_icon_asset_metadata


from srv import filter_developer_log

app = Flask(__name__)
app.logger.addFilter(filter_developer_log)
app.config.update(JSON_SORT_KEYS=False)

API_RATE_LIMIT_BUCKETS = {}
API_RATE_LIMIT_LOCK = threading.Lock()
VALID_PRIORITIES = {"Low", "Normal", "High", "Emergency"}
CUSTOM_MESSAGE_FIELDS = {
    "name",
    "type",
    "shortmessage",
    "longmessage",
    "icon",
    "color",
    "image",
    "audio",
    "expires",
    "priority",
    "vendor_specific",
    "font",
}


def int_env(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def api_client_ip():
    return str(request.remote_addr or "unknown")


def bearer_token_fingerprint():
    header = str(request.headers.get("Authorization") or "")
    if not header.lower().startswith("bearer "):
        return ""
    value = header.split(" ", 1)[1].strip()
    if not value:
        return ""
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def api_rate_key():
    token_key = bearer_token_fingerprint()
    return f"token:{token_key}" if token_key else f"ip:{api_client_ip()}"


def rate_limit_exceeded(scope, key, limit, window_seconds):
    if limit <= 0 or window_seconds <= 0:
        return False, 0
    now = time.monotonic()
    bucket_key = (scope, str(key or "unknown"))
    with API_RATE_LIMIT_LOCK:
        bucket = API_RATE_LIMIT_BUCKETS.setdefault(bucket_key, deque())
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(window_seconds - (now - bucket[0])))
            return True, retry_after
        bucket.append(now)
    return False, 0


def api_rate_limited_response(retry_after):
    response = jsonify(error="Too many requests. Please wait and try again.")
    response.status_code = 429
    response.headers["Retry-After"] = str(max(1, int(retry_after or 1)))
    return response


def check_api_rate_limit(scope, key, limit, window_seconds):
    limited, retry_after = rate_limit_exceeded(scope, key, limit, window_seconds)
    if limited:
        return api_rate_limited_response(retry_after)
    return None


@app.before_request
def enforce_api_rate_limits():
    if str(os.getenv("API_RATE_LIMIT_ENABLE", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return None
    key = api_rate_key()
    has_token = bool(bearer_token_fingerprint())
    minute_default = 300 if has_token else 90
    checks = [
        ("api-minute", key, int_env("API_RATE_LIMIT_PER_MINUTE", minute_default), 60),
        ("api-hour", key, int_env("API_RATE_LIMIT_PER_HOUR", 3000), 3600),
    ]
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        checks.append(("api-write-minute", key, int_env("API_RATE_LIMIT_WRITE_PER_MINUTE", 120), 60))
    for scope, rate_key, limit, window_seconds in checks:
        response = check_api_rate_limit(scope, rate_key, limit, window_seconds)
        if response is not None:
            return response
    return None


def enforce_api_send_rate_limits(token, module_id=""):
    token_id = token.get("id") if isinstance(token, dict) else ""
    user_id = token.get("user_id") if isinstance(token, dict) else ""
    sender_key = f"token:{token_id or api_rate_key()}:module:{module_id or 'api'}"
    checks = [
        ("api-send-minute", sender_key, int_env("API_SEND_RATE_LIMIT_PER_MINUTE", 30), 60),
        ("api-send-hour", sender_key, int_env("API_SEND_RATE_LIMIT_PER_HOUR", 300), 3600),
    ]
    if user_id not in (None, ""):
        checks.append(("api-send-user-minute", user_id, int_env("API_SEND_USER_RATE_LIMIT_PER_MINUTE", 60), 60))
    for scope, key, limit, window_seconds in checks:
        response = check_api_rate_limit(scope, key, limit, window_seconds)
        if response is not None:
            return response
    return None


def current_token():
    ensure_api_token_schema()
    header = str(request.headers.get("Authorization") or "")
    if not header.lower().startswith("bearer "):
        return None
    token_value = header.split(" ", 1)[1].strip()
    if not token_value:
        return None
    rows = query_all(
        """
        SELECT
            t.id, t.user_id, t.token_hash, t.expires_at, u.username, u.role,
            u.adminperm, u.userperm, u.restrict_messages, u.restrict_groups
        FROM api_tokens t
        JOIN users u ON u.id = t.user_id
        ORDER BY t.created_at DESC, t.id DESC
        """
    )
    record = next((row for row in rows if verify_api_token_value(token_value, row.get("token_hash"))), None)
    if not record:
        return None
    expires_at = record.get("expires_at")
    if expires_at and str(expires_at) not in {"0000-00-00 00:00:00", "None"}:
        row = query_one("SELECT NOW() AS now_value")
        now_value = row.get("now_value") if row else None
        if isinstance(expires_at, str):
            expires_at = datetime.strptime(expires_at.split(".", 1)[0], "%Y-%m-%d %H:%M:%S")
        if now_value and expires_at <= now_value:
            return None
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE api_tokens SET last_used_at=NOW() WHERE id=%s", (record["id"],))
        conn.commit()
    finally:
        conn.close()
    return record


def require_token():
    token = current_token()
    if token:
        return token
    response = jsonify(error="Unauthorized")
    response.status_code = 401
    response.headers["WWW-Authenticate"] = 'Bearer realm="Open Paging Server API"'
    return response


def payload_dict():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = request.form.to_dict(flat=False)
        payload = {key: value[0] if len(value) == 1 else value for key, value in payload.items()}
    return payload if isinstance(payload, dict) else {}


def clean_group_value(value):
    if isinstance(value, (list, tuple, set)):
        parts = []
        for item in value:
            parts.extend(str(item or "").replace(",", ".").split("."))
    else:
        parts = str(value or "").replace(",", ".").split(".")
    clean = []
    for part in parts:
        part = part.strip()
        if part and part not in clean:
            clean.append(part)
    return ".".join(clean)


def validate_groups(group_value):
    groups = clean_group_value(group_value)
    groups, _removed_all = apply_all_recipients_policy(groups)
    if not groups:
        return "", "group_id is required"
    if groups == "0":
        return groups, ""
    missing = []
    for group_id in groups.split("."):
        if not query_one("SELECT id FROM `groups` WHERE id=%s LIMIT 1", (group_id,)):
            missing.append(group_id)
    if missing:
        return "", "Group not found: " + ", ".join(missing)
    return groups, ""


def token_can_target_groups(token, group_value):
    allowed = accessible_group_ids_for_user(token)
    if allowed is None:
        return True
    if group_value == "0":
        return False
    return all(user_can_access_group(token, group_id) for group_id in group_value.split("."))


def token_can_view_broadcast(token, broadcast_row):
    allowed_groups = accessible_group_ids_for_user(token)
    if allowed_groups is not None:
        group_ids = {
            part.strip()
            for part in str(broadcast_row.get("groups") or "").replace(",", ".").split(".")
            if part.strip()
        }
        if "0" not in group_ids and not group_ids.intersection(allowed_groups):
            return False
    allowed_messages = accessible_message_ids_for_user(token)
    message_id = str(broadcast_row.get("template_id") or "").strip()
    return not message_id or allowed_messages is None or message_id in allowed_messages


def resolve_module(payload):
    raw_module_id = payload.get("module_id") or payload.get("module") or ""
    module_id = safe_module_key(raw_module_id)
    if raw_module_id and not module_id:
        return "", (jsonify(error="module_id is invalid"), 400)
    if not module_id:
        return "", None
    if module_id == "siptrunks":
        return module_id, None
    packages = endpoints.discover_endpoint_packages(extract_if_trusted=True)
    package = packages.get(module_id)
    if not package or not package.get("trusted"):
        return "", (jsonify(error="Input module is not trusted or is not installed"), 403)
    endpoints.upsert_module_package_registry(packages)
    manifest = package.get("manifest") or {}
    input_type = manifest.get("input_type") or manifest.get("type") or "Output"
    if not endpoints.module_type_has_input(input_type):
        return "", (jsonify(error="Module type must be Input or Input+Output to send messages"), 403)
    row = query_one("SELECT enabled FROM endpointmodulesloaded WHERE `dir`=%s LIMIT 1", (module_id,))
    if row and str(row.get("enabled") or "").strip().lower() != "true":
        return "", (jsonify(error="Input module is disabled"), 403)
    return module_id, None


def resolve_sender(payload, token, module_id=""):
    if module_id:
        sender_id = str(payload.get("sender_id") or payload.get("user_id") or "").strip()
        if sender_id:
            row = query_one("SELECT id, username FROM users WHERE id=%s LIMIT 1", (sender_id,))
            if not row:
                return "", (jsonify(error="Sender user not found"), 404)
            return row.get("username") or f"user:{row.get('id')}", None
        sender = str(payload.get("sender") or payload.get("sender_name") or "").strip()
        if sender:
            return sender[:100], None
    return token.get("username") or "API", None


def request_priority(payload, default=None):
    priority = str(payload.get("priority") or default or "").strip()
    if not priority:
        return None, ""
    if priority not in VALID_PRIORITIES:
        return None, "priority must be one of " + ", ".join(sorted(VALID_PRIORITIES))
    return priority, ""


def request_vendor_specific(payload, module_id=""):
    keys = ["vendor_specific", "vendor_parameters", "module_parameters"]
    raw = next((payload.get(key) for key in keys if key in payload), None)
    if raw in (None, ""):
        return None
    if module_id:
        decoded = parse_vendor_specific(raw)
        if decoded and module_id in decoded:
            return serialize_vendor_specific(decoded)
        return serialize_vendor_specific({module_id: raw})
    if isinstance(raw, dict):
        return serialize_vendor_specific(raw)
    decoded = parse_vendor_specific(raw)
    return serialize_vendor_specific(decoded) if decoded else str(raw)


def create_api_custom_broadcast(values, groups, sender):
    ensure_message_vendor_schema()
    conn = db()
    try:
        with conn.cursor() as cur:
            broadcast_id, expires_rule = create_custom_broadcast(cur, values, groups=groups, sender=sender)
            trigger_priority = values.get("priority")
            if str(trigger_priority or "").strip().lower() != "emergency":
                expire_message_rule_broadcasts(
                    cur,
                    expires_rule,
                    [broadcast_id],
                    trigger_groups=groups,
                )
                expire_any_message_rule_broadcasts(
                    cur,
                    [broadcast_id],
                    trigger_groups=groups,
                )
        conn.commit()
        return broadcast_id
    finally:
        conn.close()


def message_payload_values(payload, token, existing=None):
    existing = existing or {}
    columns = table_columns("messages")
    values = {}
    supported_fields = {
        "name", "type", "shortmessage", "longmessage", "audio", "image", "icon",
        "color", "expires", "priority", "font", "public_message", "response_form",
        "vendor_specific",
    }
    unsupported_fields = set(payload) - supported_fields
    if unsupported_fields:
        raise ValueError("Unsupported message fields: " + ", ".join(sorted(unsupported_fields)))
    string_fields = {
        "name", "shortmessage", "longmessage", "image", "icon", "color",
        "expires", "priority", "font",
    }
    for field in string_fields:
        if field not in payload:
            continue
        value = payload[field]
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        values[field] = value.strip() if field in {"name", "image", "icon", "color", "expires", "priority", "font"} else value

    if "audio" in payload:
        audio = payload["audio"]
        if isinstance(audio, (list, tuple)):
            if not all(isinstance(item, str) for item in audio):
                raise ValueError("audio entries must be strings")
            audio = ":".join(item.strip() for item in audio if item.strip())
        elif audio is None:
            audio = ""
        elif not isinstance(audio, str):
            raise ValueError("audio must be a string or an array of strings")
        values["audio"] = audio

    if "type" in payload:
        message_type = payload["type"]
        allowed_types = {"text", "audio", "text+audio"}
        if not isinstance(message_type, str) or message_type not in allowed_types:
            raise ValueError("type must be text, audio, or text+audio")
        values["type"] = message_type

    if "name" in values and (not values["name"] or len(values["name"]) > 255):
        raise ValueError("name is required and must be 255 characters or fewer")
    if "priority" in values and values["priority"] not in VALID_PRIORITIES:
        raise ValueError("priority must be one of " + ", ".join(sorted(VALID_PRIORITIES)))
    if "color" in values:
        color = values["color"].lstrip("#").upper()
        if color and (len(color) != 6 or any(char not in "0123456789ABCDEF" for char in color)):
            raise ValueError("color must be a 6 character hex value")
        values["color"] = color
    if "expires" in values:
        values["expires"] = normalize_message_expiration_value(values["expires"]) or "manual"
    if "font" in values:
        font = normalize_message_font(values["font"])
        if values["font"] and not font:
            raise ValueError("font is not supported")
        values["font"] = font

    for field in ("image", "icon"):
        if field not in values or not values[field]:
            continue
        value = values[field]
        if field == "image" and image_web_url(value):
            continue
        if any(char in value for char in "/\\:"):
            raise ValueError(f"{field} must be an asset name" + (" or web URL" if field == "image" else ""))
        asset_name = asset_filename(value)
        path = asset_path(asset_name) if asset_name else None
        if not path or not path.is_file() or not user_can_access_asset(token, path.name):
            raise ValueError(f"{field} asset is unavailable")
        metadata = message_icon_asset_metadata(Path(path), image=field == "image")
        if not metadata.get("supported"):
            raise ValueError(metadata.get("reason") or f"{field} asset is unsupported")
        values[field] = path.name

    if "public_message" in payload:
        public_message = payload["public_message"]
        if public_message is None:
            values["public_message"] = None
        elif isinstance(public_message, dict):
            if set(public_message) - {"shortmessage", "longmessage", "audio", "icon", "image", "font", "color"}:
                raise ValueError("public_message contains unsupported fields")
            if not all(isinstance(value, str) for value in public_message.values()):
                raise ValueError("public_message values must be strings")
            values["public_message"] = json.dumps(
                public_message,
                ensure_ascii=False,
            )
        elif isinstance(public_message, str) and public_message_values(public_message) is not None:
            values["public_message"] = public_message
        else:
            raise ValueError("public_message must be an object or a valid public-message JSON string")

    if "response_form" in payload:
        response_form = payload["response_form"]
        if isinstance(response_form, str):
            if len(response_form) > 65536:
                raise ValueError("response_form is too large")
            try:
                response_form = json.loads(response_form)
            except ValueError:
                raise ValueError("response_form must be valid JSON") from None
        normalized = normalize_form(response_form)
        values["response_form"] = json.dumps(normalized, ensure_ascii=False) if normalized else None

    if "vendor_specific" in payload:
        values["vendor_specific"] = request_vendor_specific(payload) or ""

    has_media_fields = any(field in payload for field in ("audio", "shortmessage", "longmessage", "image"))
    if existing:
        combined = {**existing, **values}
        if has_media_fields or "type" in values:
            has_audio = bool(combined.get("audio"))
            has_text = bool(
                str(combined.get("shortmessage") or "").strip()
                or str(combined.get("longmessage") or "").strip()
                or str(combined.get("image") or "").strip()
            )
            if not has_audio and not has_text:
                raise ValueError("Enter a message or add audio or an image")
            derived_type = "text+audio" if has_audio and has_text else ("audio" if has_audio else "text")
            if "type" in values and values["type"] != derived_type:
                raise ValueError("type must match the message's text and audio content")
            if "type" not in values and str(existing.get("type") or "") in {"text", "audio", "text+audio"}:
                values["type"] = derived_type
    elif "type" in columns:
        has_audio = bool(values.get("audio"))
        has_text = bool(
            str(values.get("shortmessage") or "").strip()
            or str(values.get("longmessage") or "").strip()
            or str(values.get("image") or "").strip()
        )
        if not has_audio and not has_text:
            raise ValueError("Enter a message or add audio or an image")
        derived_type = "text+audio" if has_audio and has_text else ("audio" if has_audio else "text")
        if "type" in values and values["type"] != derived_type:
            raise ValueError("type must match the message's text and audio content")
        values["type"] = derived_type

    if not existing and not values.get("name"):
        raise ValueError("name is required")
    if not existing:
        values.setdefault("expires", "manual")
        values.setdefault("priority", "Normal")
        values.setdefault("vendor_specific", "")
    if values and not (values.keys() & columns):
        raise ValueError("No supported message fields were provided")
    return values


@app.errorhandler(404)
def not_found(_exc):
    return jsonify(error="Not found"), 404


@app.route("/")
def index():
    return jsonify(service="Open Paging Server API")


@app.route("/health")
def health():
    return jsonify(service="Open Paging Server API", status="ok")


@app.route("/messages")
def messages():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not (can_send_messages(token) or can_manage_messages(token)):
        return jsonify(error="Forbidden"), 403
    ensure_message_vendor_schema()
    rows = query_all(
        """
        SELECT messageid, name, type, shortmessage, longmessage, color, audio, image, expires, priority, vendor_specific, font
        FROM messages
        ORDER BY name ASC
        """
    )
    return jsonify(messages=filter_message_rows_for_user(token, rows))


@app.route("/groups")
def groups():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not (can_send_messages(token) or can_manage_groups(token)):
        return jsonify(error="Forbidden"), 403
    rows = query_all("SELECT id, name, members FROM `groups` ORDER BY name ASC")
    return jsonify(groups=filter_group_rows_for_user(token, rows))


@app.route("/messages/<message_id>")
def message(message_id):
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not (can_send_messages(token) or can_manage_messages(token)):
        return jsonify(error="Forbidden"), 403
    ensure_message_vendor_schema()
    row = query_one("SELECT * FROM messages WHERE messageid=%s LIMIT 1", (message_id,))
    if not row:
        return jsonify(error="Message not found"), 404
    if not user_can_access_message(token, message_id):
        return jsonify(error="Forbidden"), 403
    return jsonify(message=row)


@app.route("/messages", methods=["POST"])
def create_message():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_create_messages(token):
        return jsonify(error="Forbidden"), 403
    if demo_mode_enabled():
        return jsonify(error="Message changes are unavailable in Demo Mode"), 403
    payload = payload_dict()
    try:
        ensure_message_vendor_schema()
        ensure_identity_access_schema()
        values = message_payload_values(payload, token)
    except (RuntimeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    columns = table_columns("messages")
    values["messageid"] = next_message_id()
    if "owner_user_id" in columns:
        values["owner_user_id"] = token.get("user_id")
    insert = {key: value for key, value in values.items() if key in columns}
    if not {"messageid", "name"}.issubset(insert):
        return jsonify(error="Message storage is missing required fields"), 500
    execute(
        f"INSERT INTO messages ({', '.join('`' + key + '`' for key in insert)}) "
        f"VALUES ({', '.join(['%s'] * len(insert))})",
        tuple(insert.values()),
    )
    return jsonify(status="created", message_id=str(values["messageid"])), 201


@app.route("/messages/<message_id>", methods=["PATCH"])
def edit_message(message_id):
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_edit_messages(token):
        return jsonify(error="Forbidden"), 403
    if demo_mode_enabled():
        return jsonify(error="Message changes are unavailable in Demo Mode"), 403
    ensure_message_vendor_schema()
    row = query_one("SELECT * FROM messages WHERE messageid=%s LIMIT 1", (message_id,))
    if not row:
        return jsonify(error="Message not found"), 404
    if not user_can_access_message(token, message_id):
        return jsonify(error="Forbidden"), 403
    try:
        values = message_payload_values(payload_dict(), token, existing=row)
    except (RuntimeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    if not values:
        return jsonify(error="At least one supported message field is required"), 400
    columns = table_columns("messages")
    updates = {key: value for key, value in values.items() if key in columns}
    if not updates:
        return jsonify(error="No supported message fields were provided"), 400
    execute(
        f"UPDATE messages SET {', '.join('`' + key + '`=%s' for key in updates)} WHERE messageid=%s",
        tuple(updates.values()) + (message_id,),
    )
    return jsonify(status="updated", message_id=message_id)


@app.route("/messages/<message_id>", methods=["DELETE"])
def delete_message(message_id):
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_delete_messages(token):
        return jsonify(error="Forbidden"), 403
    if demo_mode_enabled():
        return jsonify(error="Message changes are unavailable in Demo Mode"), 403
    ensure_identity_access_schema()
    row = query_one("SELECT messageid FROM messages WHERE messageid=%s LIMIT 1", (message_id,))
    if not row:
        return jsonify(error="Message not found"), 404
    if not user_can_access_message(token, message_id):
        return jsonify(error="Forbidden"), 403
    delete_message_access_records(message_id)
    execute("DELETE FROM messages WHERE messageid=%s", (message_id,))
    return jsonify(status="deleted", message_id=message_id)


@app.route("/broadcasts")
def broadcasts():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not (can_access_page(token, "history") or can_manage_broadcasts(token)):
        return jsonify(error="Forbidden"), 403
    try:
        limit = int(request.args.get("limit", "50"))
        offset = int(request.args.get("offset", "0"))
    except (TypeError, ValueError):
        return jsonify(error="limit and offset must be integers"), 400
    if limit < 1 or limit > 100:
        return jsonify(error="limit must be between 1 and 100"), 400
    if offset < 0:
        return jsonify(error="offset must not be negative"), 400
    rows = query_all(
        """
        SELECT id, name, shortmessage, longmessage, type, priority, sender,
               `groups`, issued, expires, delivery, template_id
        FROM broadcasts
        ORDER BY issued DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        (limit, offset),
    )
    visible_rows = [row for row in rows if token_can_view_broadcast(token, row)]
    return jsonify(broadcasts=visible_rows, limit=limit, offset=offset)


@app.route("/broadcasts/<broadcast_id>")
def broadcast(broadcast_id):
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not (can_access_page(token, "history") or can_manage_broadcasts(token)):
        return jsonify(error="Forbidden"), 403
    row = query_one(
        """
        SELECT id, name, shortmessage, longmessage, type, priority, sender,
               `groups`, issued, expires, delivery, template_id
        FROM broadcasts
        WHERE id=%s
        LIMIT 1
        """,
        (broadcast_id,),
    )
    if not row:
        return jsonify(error="Broadcast not found"), 404
    if not token_can_view_broadcast(token, row):
        return jsonify(error="Broadcast not found"), 404
    return jsonify(broadcast=row)


@app.route("/history")
def history():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_access_page(token, "history"):
        return jsonify(error="Forbidden"), 403
    try:
        limit = int(request.args.get("limit", "50"))
        offset = int(request.args.get("offset", "0"))
    except (TypeError, ValueError):
        return jsonify(error="limit and offset must be integers"), 400
    if limit < 1 or limit > 100:
        return jsonify(error="limit must be between 1 and 100"), 400
    if offset < 0:
        return jsonify(error="offset must not be negative"), 400
    rows = query_all(
        "SELECT timestamp, message, icon FROM history "
        "ORDER BY timestamp DESC LIMIT %s OFFSET %s",
        (limit, offset),
    )
    return jsonify(history=rows, limit=limit, offset=offset)


@app.route("/endpoint-modules")
def endpoint_modules():
    token = require_token()
    if not isinstance(token, dict):
        return token
    packages = endpoints.discover_endpoint_packages(extract_if_trusted=True)
    modules = []
    for module_id, package in sorted(packages.items()):
        if not package.get("trusted"):
            continue
        manifest = package.get("manifest") or {}
        modules.append(
            {
                "module": module_id,
                "name": manifest.get("name") or module_id,
                "description": manifest.get("description") or "",
                "version": manifest.get("version") or "",
                "developer": manifest.get("developer") or "",
                "input_type": manifest.get("input_type") or manifest.get("type") or "Output",
            }
        )
    return jsonify(modules=modules)


@app.route("/send-message", methods=["POST"])
def send_message():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_send_messages(token):
        return jsonify(error="Forbidden"), 403
    payload = payload_dict()
    module_id, module_error = resolve_module(payload)
    if module_error:
        return module_error
    rate_response = enforce_api_send_rate_limits(token, module_id)
    if rate_response is not None:
        return rate_response
    sender, sender_error = resolve_sender(payload, token, module_id)
    if sender_error:
        return sender_error
    message_id = str(payload.get("message_id") or "").strip()
    group_id, group_error = validate_groups(payload.get("group_id") or payload.get("groups") or payload.get("group_ids"))
    if group_error:
        return jsonify(error=group_error), 400
    if not token_can_target_groups(token, group_id):
        return jsonify(error="Forbidden: one or more recipient groups are not accessible to this user"), 403
    if not message_id:
        return send_custom_message_payload(payload, token, module_id, sender, group_id)
    message = query_one("SELECT messageid, name FROM messages WHERE messageid=%s LIMIT 1", (message_id,))
    if not message:
        return jsonify(error="Message not found"), 404
    if not user_can_access_message(token, message_id):
        return jsonify(error="Forbidden"), 403
    ensure_message_vendor_schema()
    priority, priority_error = request_priority(payload)
    if priority_error:
        return jsonify(error=priority_error), 400
    overrides = {}
    if "font" in payload:
        from srv.web.font_support import normalize_message_font
        overrides["font"] = normalize_message_font(payload.get("font"))
    if priority:
        overrides["priority"] = priority
    vendor_specific = request_vendor_specific(payload, module_id)
    if vendor_specific is not None:
        overrides["vendor_specific"] = vendor_specific
    create_broadcast(message_id, group_id, sender, overrides=overrides or None)
    return jsonify(
        status="sent",
        mode="template",
        module_id=module_id or None,
        sender=sender,
        message_id=message_id,
        group_id=group_id,
        message_name=message.get("name"),
    )


def send_custom_message_payload(payload, _token, module_id, sender, group_id):
    msg_type = str(payload.get("type") or payload.get("message_type") or "").strip()
    if not msg_type:
        return jsonify(error="message_id is required unless a custom message type is provided"), 400
    priority, priority_error = request_priority(payload, default="Normal")
    if priority_error:
        return jsonify(error=priority_error), 400
    values = {key: payload.get(key, "") for key in CUSTOM_MESSAGE_FIELDS}
    image = values.get("image")
    if image is not None and not isinstance(image, str):
        return jsonify(error="image must be an asset name, web URL, or absolute local path"), 400
    image = (image or "").strip()
    if image and any(char in image for char in "/\\:") and not image_web_url(image):
        if not module_id or not Path(image).is_absolute() or image.startswith(("//", "\\\\")):
            return jsonify(error="A local image path must be absolute and supplied by an input module"), 400
    values["image"] = image
    from srv.web.font_support import normalize_message_font
    values["font"] = normalize_message_font(values.get("font"))
    values["type"] = msg_type
    values["name"] = values.get("name") or "Custom message"
    values["priority"] = priority or "Normal"
    if isinstance(values.get("audio"), (list, tuple)):
        values["audio"] = ":".join(str(item).strip() for item in values["audio"] if str(item).strip())
    vendor_specific = request_vendor_specific(payload, module_id)
    values["vendor_specific"] = vendor_specific or ""
    broadcast_id = create_api_custom_broadcast(values, group_id, sender)
    return jsonify(
        status="sent",
        mode="custom",
        module_id=module_id or None,
        sender=sender,
        broadcast_id=broadcast_id,
        group_id=group_id,
        priority=values["priority"],
    )


@app.route("/send-custom-message", methods=["POST"])
def send_custom_message():
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_send_messages(token):
        return jsonify(error="Forbidden"), 403
    payload = payload_dict()
    module_id, module_error = resolve_module(payload)
    if module_error:
        return module_error
    rate_response = enforce_api_send_rate_limits(token, module_id)
    if rate_response is not None:
        return rate_response
    sender, sender_error = resolve_sender(payload, token, module_id)
    if sender_error:
        return sender_error
    group_id, group_error = validate_groups(payload.get("group_id") or payload.get("groups") or payload.get("group_ids"))
    if group_error:
        return jsonify(error=group_error), 400
    if not token_can_target_groups(token, group_id):
        return jsonify(error="Forbidden: one or more recipient groups are not accessible to this user"), 403
    return send_custom_message_payload(payload, token, module_id, sender, group_id)


@app.route("/cap/<endpoint_id>", methods=["POST"])
def receive_cap(endpoint_id):
    token = require_token()
    if not isinstance(token, dict):
        return token
    if not can_send_messages(token):
        return jsonify(error="Forbidden"), 403
    rate_response = enforce_api_send_rate_limits(token)
    if rate_response is not None:
        return rate_response
    match = cap_inbound.INPUT_ID.fullmatch(endpoint_id)
    if not match:
        return jsonify(error="CAP inbound endpoint not found"), 404
    cap_inbound.ensure_schema(execute)
    row = cap_inbound.endpoint(query_all, match[1])
    if not row or row["mode"] != "push" or not row["enabled"]:
        return jsonify(error="CAP inbound endpoint not found"), 404
    if request.args.getlist("group_id"):
        return jsonify(error="Recipient groups are set by the CAP inbound endpoint"), 400
    try:
        groups = cap_inbound.configured_groups(query_all, row["group_ids"])
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    if not token_can_target_groups(token, groups):
        return jsonify(error="Forbidden: one or more recipient groups are not accessible to this user"), 403
    if request.mimetype not in {cap.CONTENT_TYPE, "application/cap+xml", "application/xml", "text/xml"}:
        return jsonify(error="Expected CAP XML"), 415
    request.max_content_length = cap.MAX_BODY
    try:
        kind, identifier, broadcast_id, created = cap_inbound.ingest(
            request.get_data(cache=False), row, groups, db, ensure_message_vendor_schema, endpoints.log, user=token,
        )
    except cap.FilteredAlert as exc:
        return jsonify(status="ignored", reason=str(exc)), 200
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    status = "duplicate"
    if created:
        status = "queued" if broadcast_id else ("cancelled" if kind == "Cancel" else "expired")
    return jsonify(status=status, broadcast_id=broadcast_id or None, identifier=identifier), (
        202 if created and broadcast_id else 200
    )


if __name__ == "__main__":
    app.run("127.0.0.1", int(os.getenv("PORT", "8088")))
