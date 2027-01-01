from contextlib import closing
from datetime import datetime, time
from itertools import chain
import json
import re

from flask import Response, abort, jsonify, request, send_file
from pymysql.cursors import SSDictCursor

import endpoints
from sip.transparent import CALL_DETAIL_TABLE, RECORDING_TABLE, RECORDINGS_DIR
from srv.web.app import can_view_call_detail_records, current_user, h, legacy_page, legacy_user_context
from srv.web.pages.broadcasts.history_exports import (
    budgeted_chunks, export_budget, load_report_part, record_date_bounds, report_filename, save_report_plan,
)
from srv.web.pages.broadcasts.history_report import build_report
from srv.web.pages.dashboard import message_audio_button
from srv.web.pages.history.index import _format_history_time
from srv.web.pages.history_ui import (
    HISTORY_ASSETS, HISTORY_STYLE, PAGE_SIZE, checkbox_filter, history_query_inputs, page_count, render_history_page,
    render_history_results, render_history_table,
)


PATH = "/call-detail-records/"
TITLE = "Call Detail Records"
REPORT_PREFIX = "CallDetailRecords"
REPORT_KIND = "call-detail-records"
COLUMNS = {
    "timestamp": ("Timestamp", 125),
    "direction": ("Direction", 100),
    "source": ("From", 115),
    "destination": ("To", 115),
    "duration": ("Duration", 85),
    "status": ("Status", 140),
    "recording": ("Recording", 95),
}
RECORD_SELECT = (
    "SELECT started_at, direction, source, destination, status, detail, recording_id, "
    "TIMESTAMPDIFF(SECOND, started_at, COALESCE(ended_at, CURRENT_TIMESTAMP)) AS duration_seconds "
    f"FROM `{CALL_DETAIL_TABLE}`"
)
RECORD_ORDER = " ORDER BY started_at DESC, id DESC"


def format_duration(seconds):
    seconds = max(0, int(seconds or 0))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def call_label(value):
    return str(value or "").replace("-", " ").title()


def record_values(row):
    status = call_label(row["status"])
    if row["detail"]:
        status = f"{status} — {row['detail']}" if status else row["detail"]
    return {
        "timestamp": _format_history_time(row["started_at"]),
        "direction": call_label(row["direction"]),
        "source": row["source"],
        "destination": row["destination"],
        "duration": format_duration(row["duration_seconds"]),
        "status": status,
        "recording": "Available" if row["recording_id"] else "",
    }


def render_cell(row, key):
    if key == "recording" and row["recording_id"]:
        url = f"{PATH}{row['recording_id']}.wav"
        playlist = h(json.dumps([{"url": url, "stream": True}]))
        button = message_audio_button(f'data-review-playlist="{playlist}"')
        return f'<div class="history-playlist">{button}</div>'
    return h(record_values(row)[key] or "—")


def recording_response(recording_id):
    if not re.fullmatch(r"[0-9a-f]{32}", recording_id):
        abort(404)
    rows = endpoints.sip_query_all(f"SELECT id FROM `{RECORDING_TABLE}` WHERE id=%s", (recording_id,))
    path = RECORDINGS_DIR / f"{recording_id}.wav"
    if not rows or not path.is_file():
        abort(404)
    response = send_file(path, mimetype="audio/wav", conditional=True)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


def import_legacy_recordings():
    endpoints.sip_execute(
        f"INSERT INTO `{CALL_DETAIL_TABLE}` "
        "(id, sip_call_id, direction, source, destination, started_at, ended_at, status, recording_id) "
        f"SELECT r.id, r.id, 'unknown', r.source, r.destination, r.recorded_at, r.recorded_at, 'completed', r.id "
        f"FROM `{RECORDING_TABLE}` r LEFT JOIN `{CALL_DETAIL_TABLE}` c ON c.recording_id=r.id "
        "WHERE c.id IS NULL ON DUPLICATE KEY UPDATE id=VALUES(id)"
    )


def call_query(text, start, end, directions, statuses):
    conditions = []
    params = []
    if text:
        fields = ("source", "destination", "direction", "status", "detail", "sip_call_id")
        conditions.append("(" + " OR ".join(f"LOCATE(%s, LOWER(COALESCE({field}, ''))) > 0" for field in fields) + ")")
        params.extend([text.lower()] * len(fields))
    if start:
        conditions.append("started_at >= %s")
        params.append(datetime.combine(start, time.min))
    if end:
        conditions.append("started_at <= %s")
        params.append(datetime.combine(end, time.max))
    for field, values in (("direction", directions), ("status", statuses)):
        if values:
            placeholders = ", ".join(["%s"] * len(values))
            conditions.append(f"{field} IN ({placeholders})")
            params.extend(values)
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), tuple(params)


def call_page(where, params, page, limit):
    with closing(endpoints.get_dict_db_connection()) as conn, conn.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) AS total FROM `{CALL_DETAIL_TABLE}`" + where, params)
        count = cursor.fetchone()["total"]
        if limit is not None:
            count = min(count, limit)
        page = min(page, page_count(count))
        offset = (page - 1) * PAGE_SIZE
        cursor.execute(RECORD_SELECT + where + RECORD_ORDER + " LIMIT %s OFFSET %s",
                       (*params, min(PAGE_SIZE, count - offset), offset))
        return cursor.fetchall(), page, count


def pdf_response(user, records, columns, summary, filename, start=None, end=None):
    first, last = record_date_bounds(records, "started_at")
    rows = []
    for record in reversed(records):
        values = record_values(record)
        rows.append([values[key] for key in columns])
    output = build_report(
        legacy_user_context(user).get("settings") or {}, [COLUMNS[key] for key in columns], rows, first, last,
        filter_text=summary, requested_start=start, requested_end=end, title=TITLE,
        record_names=("call record", "call records"),
    )
    response = send_file(output, mimetype="application/pdf", as_attachment=True, download_name=filename)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


def call_report(user, where, params, limit, columns, summary, start, end):
    sql = RECORD_SELECT + where + RECORD_ORDER
    if limit is not None:
        sql += " LIMIT %s"
        params = (*params, limit)
    with closing(endpoints.get_dict_db_connection()) as conn, conn.cursor(SSDictCursor) as cursor:
        cursor.execute(sql, params)
        chunks = budgeted_chunks(
            ((row, 1024 + 700 * len(columns) + 12 * len(str(row).encode("utf-8"))) for row in cursor),
            export_budget(),
        )
        records = next(chunks, [])
        second = next(chunks, None)
        if second is not None:
            token, parts = save_report_plan(
                user["id"], chain((records, second), chunks),
                {"kind": REPORT_KIND, "text": summary, "start": start, "end": end, "columns": columns},
                date_field="started_at",
            )
            return jsonify(token=token, parts=parts), 409, {"Cache-Control": "private, no-store"}

    if not records and request.args.get("allow_empty") != "1":
        return Response(status=204, headers={"Cache-Control": "private, no-store"})
    first, last = record_date_bounds(records, "started_at")
    filename = report_filename(start or first, end or last, prefix=REPORT_PREFIX)
    return pdf_response(user, records, columns, summary, filename, start, end)


def call_report_part(user):
    part = request.args.get("part", 0, type=int)
    result = load_report_part(user["id"], request.args.get("token", ""), part, report_kind=REPORT_KIND)
    if not result:
        abort(404)
    plan, records = result
    filename = report_filename(plan["first"], plan["last"], part, prefix=REPORT_PREFIX)
    return pdf_response(user, records, plan["columns"], plan["text"], filename)


def handle_request(recording_id=None):
    user = current_user()
    if not can_view_call_detail_records(user):
        abort(403)
    endpoints.ensure_siptrunks_schema()
    if recording_id is not None:
        return recording_response(recording_id)
    output_format = request.args.get("format")
    if output_format == "pdf-part":
        return call_report_part(user)

    text, start_text, end_text, start, end, columns, page, limit_text, limit, results = history_query_inputs(COLUMNS)
    if output_format == "pdf" and results:
        abort(400)
    import_legacy_recordings()
    filters = []
    selections = []
    options = endpoints.sip_query_all(f"SELECT DISTINCT direction, status FROM `{CALL_DETAIL_TABLE}`")
    for field, label in (("direction", "Direction"), ("status", "Status")):
        values = {value: call_label(value) for value in sorted({row[field] for row in options if row[field]})}
        selected = tuple(dict.fromkeys(value for value in request.args.getlist(field) if value))
        if any(value not in values for value in selected):
            abort(400)
        selections.append(selected)
        filters.append(checkbox_filter(f"Filter {label}", field, values, selected, f"Any {field}"))
    directions, statuses = selections
    where, params = call_query(text, start, end, directions, statuses)
    if output_format == "pdf":
        summary = [text] if text else []
        for label, selected in (("Direction", directions), ("Status", statuses)):
            if selected:
                summary.append(f"{label}: " + ", ".join(map(call_label, selected)))
        return call_report(user, where, params, limit, columns, "\n".join(summary), start, end)
    if not results:
        records, page, count = call_page(where, params, page, limit)
        query = [("query", "1"), ("text", text), ("from", start_text), ("to", end_text), ("limit", limit_text)]
        query.extend(("direction", value) for value in directions)
        query.extend(("status", value) for value in statuses)
        if columns != list(COLUMNS):
            query.extend(("column", key) for key in columns)
        table = render_history_table(records, columns, COLUMNS, render_cell, TITLE, "call records")
        results = render_history_results(
            table, page, count, len(records), query, path=PATH, singular="call record", plural="call records",
        )

    header = f'<div class="page-header header-actions"><h1>{TITLE}</h1></div>'
    body = render_history_page(
        TITLE, PATH, "Search callers, destinations, or statuses", "Searching for call records",
        f"{REPORT_PREFIX}.pdf", "".join(filters), COLUMNS, columns, text, start_text, end_text, limit_text, results,
    )
    return legacy_page(
        TITLE, legacy_user_context(user), REPORT_KIND, HISTORY_STYLE, header + body, extra_after=HISTORY_ASSETS,
    )
