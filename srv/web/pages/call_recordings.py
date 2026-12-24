import re

from flask import abort, send_file

import endpoints
from sip.transparent import CALL_DETAIL_TABLE, RECORDING_TABLE, RECORDINGS_DIR
from srv.web.app import (
    can_view_call_detail_records, current_user, h, legacy_page, legacy_user_context, locale_datetime_text,
)


def format_duration(seconds):
    seconds = max(0, int(seconds or 0))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def render_record(row):
    timestamp = h(locale_datetime_text(row["started_at"]))
    direction = h(str(row["direction"] or "").title())
    source = h(row["source"])
    destination = h(row["destination"])
    duration = h(format_duration(row["duration_seconds"]))
    status = h(str(row["status"] or "").replace("-", " ").title())
    if row["detail"]:
        status += f" — {h(row['detail'])}"
    recording = (
        f'<audio controls preload="none" src="/call-detail-records/{h(row["recording_id"])}.wav"></audio>'
        if row["recording_id"] else "—"
    )
    return (
        f"<tr><td>{timestamp}</td><td>{direction}</td><td>{source}</td><td>{destination}</td>"
        f"<td>{duration}</td><td>{status}</td><td>{recording}</td></tr>"
    )


def handle_request(recording_id=None):
    user = current_user()
    if not can_view_call_detail_records(user):
        abort(403)
    endpoints.ensure_siptrunks_schema()
    if recording_id is not None:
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

    endpoints.sip_execute(
        f"INSERT INTO `{CALL_DETAIL_TABLE}` "
        "(id, sip_call_id, direction, source, destination, started_at, ended_at, status, recording_id) "
        f"SELECT r.id, r.id, 'unknown', r.source, r.destination, r.recorded_at, r.recorded_at, 'completed', r.id "
        f"FROM `{RECORDING_TABLE}` r LEFT JOIN `{CALL_DETAIL_TABLE}` c ON c.recording_id=r.id "
        "WHERE c.id IS NULL"
    )
    rows = endpoints.sip_query_all(
        f"SELECT c.started_at, c.direction, c.source, c.destination, c.status, c.detail, c.recording_id, "
        "TIMESTAMPDIFF(SECOND, c.started_at, COALESCE(c.ended_at, CURRENT_TIMESTAMP)) AS duration_seconds "
        f"FROM `{CALL_DETAIL_TABLE}` c ORDER BY c.started_at DESC, c.id DESC"
    )
    records = "".join(render_record(row) for row in rows)
    body = (
        '<h1>Call Detail Records</h1><div class="records-table"><table>'
        '<thead><tr><th>Timestamp</th><th>Direction</th><th>From</th><th>To</th>'
        '<th>Duration</th><th>Status</th><th>Recording</th></tr></thead>'
        f'<tbody>{records or "<tr><td colspan=7>No call records found.</td></tr>"}</tbody></table></div>'
    )
    style = """
    .records-table{overflow:auto;border:1px solid #8885;border-radius:12px}
    .records-table table{width:100%;border-collapse:collapse;text-align:left}
    .records-table th,.records-table td{padding:10px 14px;border-bottom:1px solid #8884}
    .records-table th{background:#8882;text-transform:uppercase;font-size:.8em}
    .records-table td:first-child{white-space:nowrap}
    .records-table tr:last-child td{border-bottom:0}
    .records-table audio{height:32px;max-width:100%}
    """
    return legacy_page("Call Detail Records", legacy_user_context(user), "call-detail-records", style, body)
