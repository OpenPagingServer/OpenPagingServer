
import json
from threading import Lock


QUESTION_TYPES = ("short", "long", "choice", "checkboxes")
FORM_MESSAGES = {
    "success": "Your response was submitted.",
    "limit_message": "You have reached the response limit for this broadcast.",
    "invalid": "Check the highlighted response fields.",
}
_SCHEMA_LOCK = Lock()
_SCHEMA_READY = False


def _text(value, limit):
    return str(value or "").strip()[:limit]


def normalize_form(value):
    if not isinstance(value, dict):
        return {}
    if not value.get("enabled"):
        return {}
    questions = value.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= 25:
        raise ValueError("Add between 1 and 25 questions.")
    normalized = []
    for index, question in enumerate(questions):
        if not isinstance(question, dict):
            raise ValueError("Check the response questions.")
        label = _text(question.get("label"), 240)
        kind = question.get("type")
        if not label or kind not in QUESTION_TYPES:
            raise ValueError("Every question needs a label and a supported type.")
        options = []
        if kind in ("choice", "checkboxes"):
            raw_options = question.get("options")
            if not isinstance(raw_options, list) or len(raw_options) > 30:
                raise ValueError("Provide between 2 and 30 options for each choice question.")
            options = list(dict.fromkeys(_text(item, 160) for item in raw_options if _text(item, 160)))
            if len(options) < 2:
                raise ValueError("Provide at least two distinct options for each choice question.")
        normalized.append(dict(id=str(index + 1), label=label, type=kind, options=options, required=bool(question.get("required"))))
    mode = value.get("limit_mode", "once")
    if mode not in ("once", "custom", "unlimited"):
        raise ValueError("Choose a response limit.")
    limit = 1
    if mode == "custom":
        try:
            limit = int(value.get("limit"))
        except (ValueError, TypeError):
            raise ValueError("Enter a response limit between 1 and 1000.") from None
        if not 1 <= limit <= 1000:
            raise ValueError("Enter a response limit between 1 and 1000.")
    if mode == "unlimited":
        limit = None
    cleaned = dict(enabled=True, questions=normalized, required=bool(value.get("required")),
                   limit_mode=mode, limit=limit, notify=bool(value.get("notify") or value.get("email")))
    cleaned.update({key: _text(value.get(key), 500) or message for key, message in FORM_MESSAGES.items()})
    return cleaned


def is_audio_only(record):
    runtime = str(record.get("runtime_kind") or "").strip().lower()
    return bool(record.get("audio") or runtime in {"livepage", "bell", "linein", "multicast_linein"}) and not any(
        str(record.get(key) or "").strip() for key in ("shortmessage", "longmessage", "image")
    )


def broadcast_form(record):
    try:
        return normalize_form(json.loads(record.get("response_form") or "{}"))
    except (ValueError, TypeError):
        return {}


def form_value(form, previous=""):
    if "response_form" not in form:
        return previous
    raw = form.get("response_form") or "{}"
    if len(raw) > 65536:
        raise ValueError("The response form is too large.")
    try:
        value = json.loads(raw)
    except ValueError:
        raise ValueError("The response form could not be saved.") from None
    result = normalize_form(value)
    return json.dumps(result, ensure_ascii=False) if result else None


def validate_answers(form, answers):
    if not isinstance(answers, dict):
        raise ValueError(form["invalid"])
    validated = {}
    for question in form["questions"]:
        key, kind = question["id"], question["type"]
        value = answers.get(key, [] if kind == "checkboxes" else "")
        if kind == "checkboxes":
            valid = isinstance(value, list) and all(isinstance(item, str) and item in question["options"] for item in value)
            if valid:
                value = list(dict.fromkeys(value))
        else:
            valid = isinstance(value, str)
            if valid:
                value = value.strip()
                if kind == "choice":
                    valid = not value or value in question["options"]
                else:
                    valid = len(value) <= (10000 if kind == "long" else 500)
        if not valid or (question["required"] and not value):
            raise ValueError(form["invalid"])
        validated[key] = value
    return validated


def ensure_schema():
    global _SCHEMA_READY
    from srv.web.app import execute

    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        execute("""
            CREATE TABLE IF NOT EXISTS broadcast_recipient_activity (
              broadcast_id VARCHAR(100) NOT NULL, user_id BIGINT NOT NULL,
              seen_at DATETIME(6) DEFAULT NULL, acknowledged_at DATETIME(6) DEFAULT NULL,
              last_acknowledged_at DATETIME(6) DEFAULT NULL,
              PRIMARY KEY (broadcast_id, user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """)
        execute("""
            CREATE TABLE IF NOT EXISTS broadcast_recipient_responses (
              id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, broadcast_id VARCHAR(100) NOT NULL,
              user_id BIGINT NOT NULL, submitted_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
              answers LONGTEXT NOT NULL, notify_sender BOOLEAN NOT NULL DEFAULT FALSE,
              INDEX response_broadcast_user (broadcast_id, user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """)
        _SCHEMA_READY = True


def activity_for(broadcast_ids, user_id):
    from srv.web.app import query_all

    ids = list(broadcast_ids)
    if not ids or not str(user_id).isdigit():
        return {}
    ensure_schema()
    placeholders = ", ".join(["%s"] * len(ids))
    rows = query_all(
        f"""SELECT broadcast_id, seen_at, acknowledged_at FROM broadcast_recipient_activity
        WHERE broadcast_id IN ({placeholders}) AND user_id=%s""",
        (*ids, user_id),
    )
    return {row["broadcast_id"]: row for row in rows}


def response_count(bid, user_id):
    from srv.web.app import query_one

    ensure_schema()
    return query_one(
        "SELECT COUNT(*) AS total FROM broadcast_recipient_responses WHERE broadcast_id=%s AND user_id=%s",
        (bid, user_id),
    )["total"]


def update_activity(bid, user_id, action, form, answers=None):
    from srv.web.app import db

    ensure_schema()
    conn = db()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO broadcast_recipient_activity (broadcast_id, user_id) VALUES (%s, %s)",
                (bid, user_id),
            )
            cursor.execute(
                """SELECT acknowledged_at FROM broadcast_recipient_activity
                WHERE broadcast_id=%s AND user_id=%s FOR UPDATE""", (bid, user_id),
            )
            cursor.fetchone()
            count = None
            if form and action in ("respond", "acknowledge", "seen"):
                cursor.execute(
                    """SELECT COUNT(*) AS total FROM broadcast_recipient_responses
                    WHERE broadcast_id=%s AND user_id=%s""", (bid, user_id),
                )
                count = cursor.fetchone()["total"]
            if action == "respond":
                if not form:
                    raise ValueError("This broadcast does not collect responses.")
                if form["limit"] is not None and count >= form["limit"]:
                    raise ValueError(form["limit_message"])
                cursor.execute(
                    """INSERT INTO broadcast_recipient_responses (broadcast_id,user_id,answers,notify_sender)
                    VALUES (%s,%s,%s,%s)""",
                    (bid, user_id, json.dumps(validate_answers(form, answers), ensure_ascii=False), form["notify"]),
                )
                action = "acknowledge" if form["required"] else "seen"
            elif form.get("required") and not count and action in ("acknowledge", "seen"):
                return False
            if action in ("seen", "acknowledge"):
                ack = (
                    ", last_acknowledged_at=IF(acknowledged_at IS NULL,CURRENT_TIMESTAMP(6),last_acknowledged_at)"
                    ", acknowledged_at=COALESCE(acknowledged_at,CURRENT_TIMESTAMP(6))"
                    if action == "acknowledge" else ""
                )
                cursor.execute(
                    f"""UPDATE broadcast_recipient_activity
                    SET seen_at=COALESCE(seen_at, CURRENT_TIMESTAMP(6)){ack}
                    WHERE broadcast_id=%s AND user_id=%s""", (bid, user_id),
                )
            if action == "unread":
                cursor.execute(
                    """UPDATE broadcast_recipient_activity SET acknowledged_at=NULL, seen_at=NULL
                    WHERE broadcast_id=%s AND user_id=%s""", (bid, user_id),
                )
        conn.commit()
        return True
    finally:
        conn.close()
