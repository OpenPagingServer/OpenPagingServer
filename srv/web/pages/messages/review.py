import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from active_broadcast_store import RUNTIME_DIR
from broadcasts import (
    create_broadcast_record, expand_broadcast_record_variables,
    expire_any_message_rule_broadcasts, expire_broadcasts_triggered_by_template,
    expire_message_rule_broadcasts, insert_prepared_broadcast, message_expiration_state,
    message_expiration_trigger_targets, parse_message_expiration, read_message_image,
)
from clientd import GUEST_MEMBER_TOKEN, is_desktop_member_token
from group_features import monitor_targets_for_rows, regular_group_targets
from srv import developer_short_message, is_disk_full_error
from srv.web import scheduled_broadcasts
from srv.web.schedule_picker import PICKER_STYLE, PICKER_SCRIPT, schedule_dialog, scheduled_times
from srv.web.app import (
    settings,
    ASSET_DIR, Response, abort, all_recipients_disabled, asset_path, can_send_messages, db,
    demo_mode_enabled, endpoint_ipc, endpoint_output_capable, ensure_message_vendor_schema,
    filter_message_rows_for_user, h, legacy_page, legacy_user_context, locale_datetime_text, query_all, query_one,
    redirect, request, require_user, send_file,
    traceback, user_can_access_message, uuid,
)
from srv.web.pages.dashboard import DASHBOARD_STYLE, MARKDOWN_STYLESHEET, _cards_html, message_audio_button
from srv.web.pages.messages.navigation import DEFAULT_RETURN_PATH, message_return_path, message_url
from srv.web.pages.messages.recipients import recipient_groups
from tts import decode_tts_token, silence_duration, split_audio_entries, synthesize_tts_to_file


REVIEW_PATH = "/messages/send"
REVIEW_TTL = 900
REVIEW_STYLE = """
.review-actions{display:flex;gap:12px;justify-content:flex-end;align-items:center;flex-wrap:wrap;margin-top:16px}
.review-actions .fa-solid{flex:0 0 1em;text-align:center}
.review-actions .btn-cancel{min-inline-size:6em}
.review-actions .btn-edit{min-inline-size:10em}
.review-actions .btn-send{min-inline-size:10.5em}
.review-details h2{margin:0 0 8px;font-size:1.2rem;font-weight:500}
"""


def review_connection():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(RUNTIME_DIR / "message_reviews.sqlite3", timeout=5)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS message_reviews (
            token TEXT PRIMARY KEY, user_id TEXT NOT NULL,
            expires INTEGER NOT NULL, content TEXT NOT NULL
        )
    """)
    return conn


def review_url(token, **params):
    return message_url(REVIEW_PATH, DEFAULT_RETURN_PATH, review=token, **params)


def start_review(user, values, group_ids, *, draft=None, send_all=False, return_path=DEFAULT_RETURN_PATH):
    groups = ".".join(group_ids)
    record = create_broadcast_record(values, groups=groups)
    conn = db()
    try:
        with conn.cursor() as cursor:
            expand_broadcast_record_variables(cursor, record, source_values=values)
    finally:
        conn.close()
    record.pop("issued")
    record["expires"] = record["expires_rule"]
    record["shortmessage"] = developer_short_message(record["shortmessage"])
    token = uuid.uuid4().hex
    now = int(time.time())
    return_path = message_return_path(return_path)
    content = json.dumps({
        "record": record, "groups": group_ids, "draft": draft, "send_all": send_all, "returnto": return_path,
    })
    with closing(review_connection()) as store, store:
        store.execute("DELETE FROM message_reviews WHERE expires <= ?", (now,))
        store.execute(
            "INSERT INTO message_reviews VALUES (?, ?, ?, ?)",
            (token, str(user["id"]), now + REVIEW_TTL, content),
        )
    return redirect(message_url(REVIEW_PATH, return_path, review=token), code=303)


def load_review(user, token, *, consume=False, schedule_times=None):
    with closing(review_connection()) as store, store:
        params = (token, str(user["id"]), int(time.time()))
        if consume:
            store.execute("BEGIN IMMEDIATE")
        row = store.execute(
            "SELECT content FROM message_reviews WHERE token = ? AND user_id = ? AND expires > ?",
            params,
        ).fetchone()
        if row and consume:
            if schedule_times:
                scheduled_broadcasts.enqueue(user, json.loads(row[0]), schedule_times)
            store.execute("DELETE FROM message_reviews WHERE token = ?", (token,))
    return json.loads(row[0]) if row else None


def validate_review(user, review):
    template_id = review["record"].get("template_id")
    if template_id and (
        not user_can_access_message(user, template_id)
        or not query_one("SELECT 1 FROM messages WHERE messageid = %s LIMIT 1", (template_id,))
    ):
        abort(403)
    groups = {str(group["id"]): group for group in recipient_groups(user)}
    if not groups and review["groups"] == ["0"] and not all_recipients_disabled():
        groups["0"] = {"id": "0", "name": "All Recipients"}
    return groups


def review_media(record, media, audio_index):
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if media == "image":
        image = read_message_image(record.get("image"), asset_path)
        if not image:
            abort(404)
        return Response(image[0], mimetype=image[1], headers=headers)
    entries = split_audio_entries(record.get("audio"))
    if media != "audio" or not 0 <= audio_index < len(entries):
        abort(404)
    entry = entries[audio_index]
    from srv.plugin_audio import is_reference, resolve_clip

    if is_reference(entry):
        clip = resolve_clip(entry)
        if not clip:
            abort(404)
        response = send_file(clip, mimetype="audio/mpeg", conditional=True)
        response.headers.update(headers)
        return response
    payload = decode_tts_token(entry)
    if payload:
        try:
            with TemporaryDirectory(prefix="ops-message-review-") as temp:
                path = Path(temp) / "preview.wav"
                synthesize_tts_to_file(payload, output_path=path)
                data = path.read_bytes()
        except (OSError, RuntimeError):
            abort(404)
        return Response(data, mimetype="audio/wav", headers=headers)
    if silence_duration(entry) is not None:
        abort(404)
    path = asset_path(entry)
    if not path.is_file() or ASSET_DIR.resolve() not in path.resolve().parents:
        abort(404)
    if path.suffix.lower() not in {".wav", ".mp3", ".ogg"}:
        abort(404)
    response = send_file(path, conditional=True)
    response.headers.update(headers)
    return response


def send_reviewed_message(review, user):
    record = create_broadcast_record(review["record"], groups=".".join(review["groups"]))
    record["sender_user_id"] = user["id"]
    ensure_message_vendor_schema()
    conn = db()
    try:
        with conn.cursor() as cursor:
            broadcast_id, expires_rule = insert_prepared_broadcast(cursor, record)
            if str(record.get("priority") or "").strip().lower() != "emergency":
                groups = record["groups"]
                expire_message_rule_broadcasts(cursor, expires_rule, [broadcast_id], trigger_groups=groups)
                if record.get("template_id"):
                    expire_broadcasts_triggered_by_template(
                        cursor, record["template_id"], [broadcast_id], trigger_groups=groups,
                    )
                else:
                    expire_any_message_rule_broadcasts(cursor, [broadcast_id], trigger_groups=groups)
        conn.commit()
    finally:
        conn.close()
    return broadcast_id


def join_words(values, conjunction="and"):
    if len(values) < 2:
        return "".join(values)
    if len(values) == 2:
        return f"{values[0]} {conjunction} {values[1]}"
    return ", ".join(values[:-1]) + f", {conjunction} " + values[-1]


def endpoint_count(group_rows, fallback_all):
    targets = {
        token.lower()
        for token in regular_group_targets(group_rows) + monitor_targets_for_rows(group_rows, "messages")
        if token != GUEST_MEMBER_TOKEN and not is_desktop_member_token(token)
    }
    if not targets and not fallback_all:
        return 0
    inventory = endpoint_ipc("LIST_ENDPOINTS")
    if not inventory.get("ok", True):
        return None
    selected = set()
    for module in inventory.get("modules") or []:
        module_name = str(module.get("module") or "").strip().lower()
        if not module_name:
            continue
        for endpoint in module.get("endpoints") or []:
            endpoint_id = str(endpoint.get("id") or "").strip().lower()
            if not endpoint_id or not endpoint_output_capable(endpoint):
                continue
            aliases = {"0", "all", f"{module_name}/0", f"{module_name}/all"}
            for value in (endpoint_id, endpoint.get("name"), endpoint.get("address")):
                alias = str(value or "").strip().lower()
                if alias:
                    aliases.update({alias, f"{module_name}/{alias}"})
            if fallback_all or not targets.isdisjoint(aliases):
                selected.add((module_name, endpoint_id))
    return len(selected)


def recipient_summary(review, groups):
    rows = [groups[group] for group in review["groups"] if group in groups]
    fallback_all = review["groups"] == ["0"]
    if fallback_all or review.get("send_all"):
        recipients = "all recipients"
    else:
        recipients = join_words([h(row.get("name") or row["id"]) for row in rows])
    count = endpoint_count(rows, fallback_all)
    endpoint_text = (
        "endpoint count unavailable" if count is None
        else f"{count} {'endpoint' if count == 1 else 'endpoints'}"
    )
    return f"This broadcast will be sent to {recipients} ({endpoint_text})."


def expiration_summary(user, rule):
    state = message_expiration_state(rule)
    if state["immediate"]:
        return "This broadcast will expire once received by the user."
    conditions = []
    now = datetime.now().astimezone()
    expires, _ = parse_message_expiration(rule, issued=now)
    if expires is not None:
        seconds = int((expires - now).total_seconds())
        parts = []
        for unit, size in (("hour", 3600), ("minute", 60), ("second", 1)):
            quantity, seconds = divmod(seconds, size)
            if quantity:
                parts.append(f"{quantity} {unit}{'s' if quantity != 1 else ''}")
        estimate = locale_datetime_text(expires, seconds=False)
        conditions.append(
            f'in {join_words(parts)} from send (est. <time data-review-estimate '
            f'datetime="{h(expires.isoformat())}">{h(estimate)}</time>)'
        )
    if state["manual"]:
        conditions.append("when manually ended")
    triggers = message_expiration_trigger_targets(rule)
    if triggers["any_message"]:
        conditions.append("when any message is sent")
    elif triggers["message_ids"]:
        ids = triggers["message_ids"]
        placeholders = ", ".join(["%s"] * len(ids))
        visible = filter_message_rows_for_user(user, query_all(
            f"SELECT messageid, name FROM messages WHERE messageid IN ({placeholders})", ids,
        ))
        names = {str(row["messageid"]): row["name"] for row in visible}
        for message_id in ids:
            name = names.get(message_id)
            conditions.append(
                f'when <strong>{h(name)}</strong> is sent' if name else "when a linked message is sent"
            )
    if state["on_up"]:
        conditions.append("when the monitored service recovers")
    conditions = list(dict.fromkeys(conditions)) or ["when manually ended"]
    return f"This broadcast will expire {join_words(conditions, 'or')}."


def review_audio_button(token, record):
    playlist = []
    for index, entry in enumerate(split_audio_entries(record.get("audio"))):
        duration = silence_duration(entry)
        if duration is not None:
            playlist.append({"silence": duration})
        else:
            playlist.append({"url": review_url(token, media="audio", track=index)})
    if not playlist:
        return ""
    attributes = f'data-review-playlist="{h(json.dumps(playlist))}"'
    return f'<div class="msg-audio">{message_audio_button(attributes)}</div>'


def render_review(user, token, review, groups, error=""):
    record = review["record"]
    return_path = message_return_path(review.get("returnto", message_return_path()))
    edit_link = ""
    if review["draft"] is not None:
        edit_url = message_url("/messages/custom", return_path, draft=token)
        edit_onclick = h(f"window.location.href={json.dumps(edit_url)}")
        edit_link = (
            f'<button type="button" class="btn-edit" '
            f'onclick="{edit_onclick}">'
            '<i class="fa-solid fa-pen-to-square" aria-hidden="true"></i>Edit Message</button>'
        )
    card = _cards_html(
        [{**record, "expires": None}], preview=True, image_url=review_url(token, media="image"),
        audio_preview=review_audio_button(token, record),
    )
    available = all(group in groups for group in review["groups"])
    recipients = (
        recipient_summary(review, groups) if available
        else "Recipient groups changed. Go back and start a new send to select recipients again."
    )
    expiration = expiration_summary(user, record.get("expires_rule") or record.get("expires"))
    name = record.get("name") or ""
    username = user.get("username") or record.get("sender")
    name_html = (
        f"<h2>The message name ({h(name)}) and your username ({h(username)}) "
        "may be visible to recipients.</h2>"
    )
    submit = (
        '<button type="submit" class="btn-send message-send-entry"><i class="fa-solid fa-paper-plane" aria-hidden="true"></i>'
        'Send Message</button>' if available else ""
    )
    schedule = available and settings().get("enable_scheduled_broadcasts", "1") == "1"
    opener = '<button type="button" class="schedule-button" id="openSchedule" aria-haspopup="dialog"><i class="fa-regular fa-clock"></i>Schedule</button>' if schedule else ""
    content = f"""<h1>Review message</h1>
    {card}
    <p id="review-audio-status" role="status" hidden>Audio preview is unavailable.</p>
    <div class="review-details">
        <h2{'' if available else ' role="alert"'}>{recipients}</h2>
        <h2>{expiration}</h2>
        {name_html}
    </div>
    <form class="review-actions message-send-actions" method="post" action="{h(message_url(REVIEW_PATH, return_path, review=token))}">
        <input type="hidden" name="review" value="{h(token)}">
        <a href="{h(return_path)}" class="btn-cancel"><i class="fa-solid fa-arrow-left" aria-hidden="true"></i>Back</a>
        {edit_link}
        {opener}
        {submit}
    </form>
    {schedule_dialog(token, error) if schedule else ""}"""
    return legacy_page(
        "Review message", legacy_user_context(user), "messages", DASHBOARD_STYLE + REVIEW_STYLE + PICKER_STYLE,
        content, extra_after=(
            MARKDOWN_STYLESHEET + '<link rel="stylesheet" href="/assets/message-send-actions.css">'
            '<script defer src="/assets/message-review.js?v=5"></script>' + PICKER_SCRIPT
        ),
    )


def handle_request():
    user = require_user()
    if not isinstance(user, dict):
        return user
    if not can_send_messages(user):
        abort(403)
    token = request.values.get("review", "")
    review = load_review(user, token)
    if not review:
        abort(404)
    if review["draft"] is not None and demo_mode_enabled():
        abort(403)
    groups = validate_review(user, review)
    if request.method == "POST":
        if not all(group in groups for group in review["groups"]):
            abort(409)
        schedule_times = None
        action = request.form.get("action", "send")
        if action == "schedule":
            if settings().get("enable_scheduled_broadcasts", "1") != "1":
                abort(403)
            try:
                schedule_times = scheduled_times(request.form)
            except (ValueError, OverflowError, OSError):
                return render_review(user, token, review, groups, "Choose a valid future date and time."), 400
        elif action != "send":
            abort(400)
        try:
            review = load_review(user, token, consume=True, schedule_times=schedule_times)
        except Exception as exc:
            if not is_disk_full_error(exc):
                raise
            return render_review(
                user,
                token,
                review,
                groups,
                (
                    "Server storage is full. The schedule could not be confirmed. "
                    "Check Broadcasts before retrying."
                    if schedule_times
                    else "Server storage is full. The message was not sent. Free up storage, then try again."
                ),
            ), 507
        if not review:
            abort(409)
        return_path = message_return_path(review.get("returnto", message_return_path()))
        if schedule_times:
            return redirect(message_url("/messages/send-status", return_path, scheduled=review["record"]["id"]), code=303)
        try:
            broadcast_id = send_reviewed_message(review, user)
        except Exception as exc:
            fail_key = uuid.uuid4().hex
            try:
                (RUNTIME_DIR / f"send-debug-{fail_key}.log").write_text(traceback.format_exc(), encoding="utf-8")
            except OSError:
                pass
            extra = "&storage=full" if is_disk_full_error(exc) else ""
            return redirect(message_url("/messages/send-status", return_path, fail=fail_key) + extra, code=303)
        return redirect(message_url("/messages/send-status", return_path, bid=broadcast_id), code=303)
    media = request.args.get("media")
    if media:
        return review_media(review["record"], media, request.args.get("track", -1, type=int))
    response = render_review(user, token, review, groups)
    response.headers["Cache-Control"] = "private, no-store"
    return response
