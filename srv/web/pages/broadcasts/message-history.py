from datetime import datetime, time
from itertools import chain, islice
from pathlib import Path
import json
from urllib.parse import urlencode

from werkzeug.exceptions import BadRequest

from broadcasts import image_web_url, message_expiration_state, parse_message_expiration, read_message_image, render_message_markdown, table_columns
from group_features import fetch_group_rows
from livepaged import live_recording_path
from srv.web.app import (
    ASSET_DIR, Response, abort, accessible_group_ids_for_user, accessible_message_ids_for_user, asset_path,
    bell_feature_available, can_manage_broadcasts, can_send_messages, db, filter_group_rows_for_user, h, is_admin_user,
    jsonify, legacy_page, legacy_user_context, request, require_user, send_file,
)
from srv.web.pages.broadcasts.index import (
    broadcast_matches_scope, broadcasts_header, groups_label, kind_label,
    parse_record_datetime, sender_label, title_label,
)
from srv.web.pages.broadcasts.history_exports import (
    export_budget, load_report_part, record_date_bounds, report_chunks, report_filename, save_report_plan,
)
from srv.web.pages.broadcasts.history_report import ReportMarkdown, build_report, report_thumbnail
from srv.web.pages.dashboard import message_audio_button
from srv.web.pages.history.index import _format_history_time
from srv.web.pages.history_ui import (
    HISTORY_ASSETS, HISTORY_STYLE, PAGE_SIZE, checkbox_filter, history_query_inputs, page_count,
    render_history_page, render_history_results, render_history_table,
)
from srv.web.pages.messages.review import review_media
from tts import decode_tts_token, silence_duration, split_audio_entries


HISTORY_PATH = "/broadcasts/history"
SCAN_SIZE = 250
COLUMNS = {
    "broadcast": ("Broadcast", 140),
    "type": ("Type", 105),
    "groups": ("Recipients", 115),
    "sender": ("Sender", 100),
    "sent": ("Sent", 125),
    "expiration": ("Expiration", 125),
    "short": ("Short Message", 140),
    "long": ("Long Message", 210),
    "audio": ("Audio", 110),
    "icon": ("Icon", 68),
    "image": ("Image", 100),
}
HISTORY_TYPES = {
    "Page": "Page",
    "linein": "Line-in",
    "night_ringer": "Night Ringer",
    "TextMessage": "Visual Message",
    "AudioMessage": "Audio Message",
    "Text+AudioMessage": "Audio + Visual Message",
    "bell": "Bell",
}
LINE_IN_KINDS = {"linein", "multicast_linein"}
MEDIA_COLUMNS = {"icon", "image"}
MARKDOWN_COLUMNS = {"short", "long"}


def where_history(text, start, end, recipients=(), broadcast_types=(), *, runtime_column=False, template_column=False):
    conditions = []
    params = []
    if text:
        fields = ("name", "shortmessage", "longmessage", "sender")
        conditions.append("(" + " OR ".join(f"LOCATE(%s, LOWER(COALESCE({field}, ''))) > 0" for field in fields) + ")")
        params.extend([text.lower()] * len(fields))
    if start:
        conditions.append("issued >= %s")
        params.append(datetime.combine(start, time.min))
    if end:
        conditions.append("issued <= %s")
        params.append(datetime.combine(end, time.max))
    if recipients:
        groups = "REPLACE(REPLACE(COALESCE(`groups`, ''), '.', ','), ' ', '')"
        values = list(dict.fromkeys((*recipients, "0")))
        conditions.append("(" + " OR ".join(f"FIND_IN_SET(%s, {groups}) > 0" for _ in values) + ")")
        params.extend(values)
    if broadcast_types:
        bell = "LOWER(COALESCE(sender, '')) = 'belld'"
        if template_column:
            bell += " OR SUBSTR(LOWER(COALESCE(template_id, '')), 1, 5) = 'bell-'"
        bell = f"({bell})"
        type_conditions = []
        for kind in broadcast_types:
            if kind == "bell":
                type_conditions.append(bell)
            elif kind == "linein":
                if runtime_column:
                    type_conditions.append("runtime_kind IN ('linein', 'multicast_linein')")
            elif kind == "night_ringer":
                if runtime_column:
                    type_conditions.append("runtime_kind = 'night_ringer'")
            else:
                clause = "`type` = %s"
                params.append(kind)
                if kind == "Page" and runtime_column:
                    clause += " AND COALESCE(runtime_kind, '') NOT IN ('linein', 'multicast_linein', 'night_ringer')"
                if kind != "Page":
                    clause += " AND NOT " + bell
                type_conditions.append(f"({clause})")
        conditions.append("(" + " OR ".join(type_conditions) + ")" if type_conditions else "0 = 1")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    return where, tuple(params)


def history_query(cursor, text, start, end, recipients, broadcast_types):
    columns = table_columns(cursor, "broadcasts") if broadcast_types else set()
    return where_history(
        text, start, end, recipients, broadcast_types,
        runtime_column="runtime_kind" in columns, template_column="template_id" in columns,
    )


def matching_broadcasts(cursor, where, params, allowed_groups, allowed_templates):
    offset = 0
    scope_cache = {}
    while True:
        cursor.execute(
            "SELECT * FROM broadcasts" + where + " ORDER BY issued DESC, id DESC LIMIT %s OFFSET %s",
            (*params, SCAN_SIZE, offset),
        )
        batch = cursor.fetchall()
        for record in batch:
            if allowed_groups is None and allowed_templates is None:
                yield record
                continue
            scope = (record.get("groups"), record.get("template_id"))
            if scope not in scope_cache:
                scope_cache[scope] = broadcast_matches_scope(record, cursor, allowed_groups, allowed_templates)
            if scope_cache[scope]:
                yield record
        if len(batch) < SCAN_SIZE:
            return
        offset += SCAN_SIZE


def scoped_page(cursor, where, params, page, limit, allowed_groups, allowed_templates):
    records = []
    last_page = []
    count = 0
    matches = matching_broadcasts(cursor, where, params, allowed_groups, allowed_templates)
    for index, record in enumerate(islice(matches, limit)):
        if index % PAGE_SIZE == 0:
            last_page = []
        last_page.append(record)
        if index // PAGE_SIZE + 1 == page:
            records.append(record)
        count = index + 1
    pages = page_count(count)
    return (last_page if page > pages else records), min(page, pages), count


def history_page(user, text, start, end, page, limit, *, recipients=(), broadcast_types=()):
    allowed_groups = accessible_group_ids_for_user(user)
    allowed_templates = accessible_message_ids_for_user(user)
    conn = db()
    try:
        with conn.cursor() as cursor:
            where, params = history_query(cursor, text, start, end, recipients, broadcast_types)
            groups = filter_group_rows_for_user(user, fetch_group_rows(cursor))
            if allowed_groups is None and allowed_templates is None:
                cursor.execute("SELECT COUNT(*) AS total FROM broadcasts" + where, params)
                count = cursor.fetchone()["total"]
                if limit is not None:
                    count = min(count, limit)
                page = min(page, page_count(count))
                offset = (page - 1) * PAGE_SIZE
                cursor.execute(
                    "SELECT * FROM broadcasts" + where + " ORDER BY issued DESC, id DESC LIMIT %s OFFSET %s",
                    (*params, min(PAGE_SIZE, count - offset), offset),
                )
                return cursor.fetchall(), page, count, groups
            records, page, count = scoped_page(cursor, where, params, page, limit, allowed_groups, allowed_templates)
            return records, page, count, groups
    finally:
        conn.close()


def expiration_label(record):
    expires = parse_record_datetime(record.get("expires"))
    rule = record.get("expires_rule")
    if not rule:
        return _format_history_time(expires) if expires else "Not recorded"
    state = message_expiration_state(rule)
    if state["immediate"]:
        return "Upon receipt"

    if not expires and state["after_enabled"]:
        issued = parse_record_datetime(record.get("issued"))
        if issued:
            try:
                expires, _ = parse_message_expiration(rule, issued)
            except OverflowError:
                pass

    conditions = []
    if expires:
        conditions.append(_format_history_time(expires))
    elif state["after_enabled"]:
        minutes = state["after_minutes"]
        conditions.append(f'{minutes} {"minute" if minutes == "1" else "minutes"} after sending')
    if state["manual"]:
        conditions.append("Manual")
    if state["when_message"]:
        conditions.append("Any message" if state["any_message"] else "Linked message")
    if state["on_up"]:
        conditions.append("Service recovery")
    return " or ".join(conditions) or "Not recorded"


def audio_label(record):
    if live_recording_path(record.get("page_recording")):
        return "Recording available on server"
    labels = []
    for entry in split_audio_entries(record.get("audio")):
        pause = silence_duration(entry)
        if pause is not None:
            labels.append(f"{pause:g}s silence")
        elif decode_tts_token(entry):
            labels.append("Text to speech")
        else:
            labels.append(entry.replace("\\", "/").rsplit("/", 1)[-1])
    return "\n".join(labels)


def render_cell(key, value):
    if key in MARKDOWN_COLUMNS and value:
        return f'<div class="markdown-body history-markdown">{render_message_markdown(value)}</div>'
    return h(value or "—")


def history_type_label(record):
    if str(record.get("runtime_kind") or "").strip().lower() in LINE_IN_KINDS:
        return "Line-in"
    return kind_label(record)


def record_cells(record, groups):
    return {
        "broadcast": lambda: title_label(record),
        "type": lambda: history_type_label(record),
        "groups": lambda: groups_label(record, groups),
        "sender": lambda: sender_label(record),
        "sent": lambda: _format_history_time(record.get("issued")),
        "expiration": lambda: expiration_label(record),
        "short": lambda: record.get("shortmessage"),
        "long": lambda: record.get("longmessage"),
        "audio": lambda: audio_label(record),
    }


def history_audio_html(record):
    broadcast_id = record.get("id")
    if broadcast_id and live_recording_path(record.get("page_recording")):
        url = HISTORY_PATH + "?" + urlencode({"format": "recording", "bid": broadcast_id})
        playlist = [{"url": url, "stream": True}]
        button = message_audio_button(f'data-review-playlist="{h(json.dumps(playlist))}"')
        return f'<div class="history-playlist">{button}</div>'
    entries = split_audio_entries(record.get("audio"))
    if not broadcast_id or not entries:
        return render_cell("audio", audio_label(record))
    playlist = []
    for index, entry in enumerate(entries):
        pause = silence_duration(entry)
        if pause is not None:
            playlist.append({"silence": pause})
        else:
            url = HISTORY_PATH + "?" + urlencode({"format": "audio", "bid": broadcast_id, "track": index})
            playlist.append({"url": url})
    button = message_audio_button(f'data-review-playlist="{h(json.dumps(playlist))}"')
    return f'<div class="history-playlist">{button}</div>'


def history_image(record, key):
    value = str(record.get(key) or "").strip()
    if not value:
        return None
    if not image_web_url(value):
        root = ASSET_DIR.resolve()
        candidate = Path(value)
        try:
            if not candidate.is_absolute():
                if any(char in value for char in "/\\:"):
                    return None
                candidate = asset_path(value)
            candidate = candidate.resolve()
        except (OSError, RuntimeError, ValueError, BadRequest):
            return None
        if root not in candidate.parents:
            return None
        value = str(candidate)
    return read_message_image(value, asset_path)


def history_media_html(record, key):
    if not record.get(key):
        return "—"
    broadcast_id = record.get("id")
    if not broadcast_id:
        return "Unavailable"
    url = HISTORY_PATH + "?" + urlencode({"format": key, "bid": broadcast_id})
    label = "Broadcast icon" if key == "icon" else "Broadcast image"
    return (f'<a href="{h(url)}" target="_blank" rel="noopener">'
            f'<img class="history-thumbnail {key}" src="{h(url)}" alt="{label}" loading="lazy" '
            'onerror="this.parentElement.replaceWith(document.createTextNode(&#39;Unavailable&#39;))"></a>')


def history_media(user, kind):
    broadcast_id = request.args.get("bid", "")
    if not broadcast_id:
        abort(404)
    allowed_groups = accessible_group_ids_for_user(user)
    allowed_templates = accessible_message_ids_for_user(user)
    conn = db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM broadcasts WHERE id = %s ORDER BY issued DESC LIMIT 1", (broadcast_id,))
            record = cursor.fetchone()
            if not record or not broadcast_matches_scope(record, cursor, allowed_groups, allowed_templates):
                abort(404)
    finally:
        conn.close()
    if kind == "recording":
        path = live_recording_path(record.get("page_recording"))
        if not path:
            abort(404)
        response = send_file(path, mimetype="audio/wav", conditional=True, max_age=0)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    if kind == "audio":
        return review_media(record, "audio", request.args.get("track", -1, type=int))
    image = history_image(record, kind)
    if not image:
        abort(404)
    payload, mime = image
    return Response(payload, mimetype=mime, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


def report_image_cell(record, key):
    image = history_image(record, key)
    if image:
        return report_thumbnail(image[0]) or "Unavailable"
    return "Unavailable" if record.get(key) else ""


def report_response(user, records, groups, columns, text, start, end, filename):
    first, last = record_date_bounds(records)
    rows = []
    for record in reversed(records):
        cells = record_cells(record, groups)
        row = []
        for key in columns:
            if key in MEDIA_COLUMNS:
                row.append(report_image_cell(record, key))
            else:
                value = cells[key]()
                row.append(ReportMarkdown(str(value or "")) if key in MARKDOWN_COLUMNS else value)
        rows.append(row)
    data = legacy_user_context(user).get("settings") or {}
    output = build_report(
        data, [COLUMNS[key] for key in columns], rows, first, last, filter_text=text,
        requested_start=start, requested_end=end,
    )
    response = send_file(output, mimetype="application/pdf", as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def history_report(user, text, start, end, limit, columns, *, allow_empty=False, recipients=(), broadcast_types=()):
    allowed_groups = accessible_group_ids_for_user(user)
    allowed_templates = accessible_message_ids_for_user(user)
    conn = db()
    try:
        with conn.cursor() as cursor:
            where, params = history_query(cursor, text, start, end, recipients, broadcast_types)
            groups = filter_group_rows_for_user(user, fetch_group_rows(cursor))
            filters = [text] if text else []
            if recipients:
                labels = {str(group["id"]): group.get("name") for group in groups}
                names = ["All recipients" if key == "0" else labels.get(key) or key for key in recipients]
                filters.append("Recipients: " + ", ".join(names))
            if broadcast_types:
                filters.append("Type: " + ", ".join(HISTORY_TYPES[key] for key in broadcast_types))
            summary = "\n".join(filters)
            matches = matching_broadcasts(cursor, where, params, allowed_groups, allowed_templates)
            chunks = report_chunks(islice(matches, limit), columns, export_budget())
            records = next(chunks, [])
            second = next(chunks, None)
            if second is not None:
                token, parts = save_report_plan(
                    user["id"], chain((records, second), chunks),
                    {"text": summary, "start": start, "end": end, "columns": columns},
                )
                return jsonify(token=token, parts=parts), 409, {"Cache-Control": "private, no-store"}
    finally:
        conn.close()
    if not records and not allow_empty:
        return Response(status=204, headers={"Cache-Control": "private, no-store"})
    first, last = record_date_bounds(records)
    return report_response(user, records, groups, columns, summary, start, end, report_filename(start or first, end or last))


def history_report_part(user):
    token = request.args.get("token", "")
    part = request.args.get("part", 0, type=int)
    result = load_report_part(user["id"], token, part)
    if not result:
        abort(404)
    plan, records = result
    allowed_groups = accessible_group_ids_for_user(user)
    allowed_templates = accessible_message_ids_for_user(user)
    conn = db()
    try:
        with conn.cursor() as cursor:
            if not all(broadcast_matches_scope(record, cursor, allowed_groups, allowed_templates) for record in records):
                abort(404)
            groups = filter_group_rows_for_user(user, fetch_group_rows(cursor))
    finally:
        conn.close()
    return report_response(
        user, records, groups, plan["columns"], plan["text"], None, None,
        report_filename(plan["first"], plan["last"], part=part),
    )


def render_results(records, groups, columns):
    def cell(record, key):
        if key == "audio":
            return history_audio_html(record)
        if key in MEDIA_COLUMNS:
            return history_media_html(record, key)
        return render_cell(key, record_cells(record, groups)[key]())

    return render_history_table(records, columns, COLUMNS, cell, "Broadcast history", "broadcasts")


def handle_request():
    user = require_user()
    if not isinstance(user, dict):
        return user
    if not (is_admin_user(user) or can_manage_broadcasts(user)):
        abort(403)
    output_format = request.args.get("format")
    if output_format == "pdf-part":
        return history_report_part(user)
    if output_format in {"audio", "recording"} or output_format in MEDIA_COLUMNS:
        return history_media(user, output_format)
    recipients = tuple(dict.fromkeys(value for value in request.args.getlist("recipient") if value))
    broadcast_types = tuple(dict.fromkeys(
        "linein" if value == "multicast_linein" else value
        for value in request.args.getlist("type") if value
    ))
    group_options = {}
    if recipients or output_format != "pdf":
        conn = db()
        try:
            with conn.cursor() as cursor:
                rows = filter_group_rows_for_user(user, fetch_group_rows(cursor))
                group_options = {str(row["id"]): row.get("name") or row["id"] for row in rows}
        finally:
            conn.close()
    if any(key != "0" and key not in group_options for key in recipients):
        abort(400)
    if any(key not in HISTORY_TYPES for key in broadcast_types):
        abort(400)
    text, start_text, end_text, start, end, columns, page, limit_text, limit, results = history_query_inputs(COLUMNS)
    if output_format == "pdf":
        if results:
            abort(400)
        return history_report(
            user, text, start, end, limit, columns, allow_empty=request.args.get("allow_empty") == "1",
            recipients=recipients, broadcast_types=broadcast_types,
        )
    if not results and request.args.get("query") == "1":
        records, current, count, groups = history_page(
            user, text, start, end, page, limit, recipients=recipients, broadcast_types=broadcast_types,
        )
        params = [("query", "1"), ("text", text), ("from", start_text), ("to", end_text), ("limit", limit_text)]
        params.extend(("recipient", key) for key in recipients)
        params.extend(("type", key) for key in broadcast_types)
        if columns != list(COLUMNS):
            params.extend(("column", key) for key in columns)
        results = render_history_results(
            render_results(records, groups, columns), current, count, len(records), params,
            path=HISTORY_PATH, singular="broadcast", plural="broadcasts",
        )

    recipient_filter = checkbox_filter("Filter Recipients", "recipient", {**group_options, "0": "All recipients"}, recipients, "Any recipients")
    types = {key: label for key, label in HISTORY_TYPES.items() if key != "bell" or bell_feature_available()}
    type_filter = checkbox_filter("Filter Type", "type", types, broadcast_types, "Any type")
    content = broadcasts_header("history", True, can_send_messages(user)) + render_history_page(
        "Broadcast History", HISTORY_PATH, "Search messages or senders", "Searching for broadcasts",
        "BroadcastHistory.pdf", recipient_filter + type_filter, COLUMNS, columns, text, start_text, end_text,
        limit_text, results,
    )
    return legacy_page(
        "Broadcast History", legacy_user_context(user), "broadcasts", HISTORY_STYLE, content,
        extra_after=HISTORY_ASSETS,
    )
