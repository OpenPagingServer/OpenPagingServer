import re
from datetime import datetime

from flask import abort, send_file

import endpoints
from sip.transparent import RECORDINGS_DIR, RECORDING_TABLE
from srv.web.app import can_view_call_recordings, current_user, h, legacy_page, legacy_user_context, locale_datetime_text


def recording_timestamp(recording_id):
    if not re.fullmatch(r"[0-9a-f]{32}", recording_id):
        return "—"
    try:
        modified = (RECORDINGS_DIR / f"{recording_id}.wav").stat().st_mtime
    except OSError:
        return "—"
    return locale_datetime_text(datetime.fromtimestamp(modified))


def handle_request(recording_id=None):
    user = current_user()
    if not can_view_call_recordings(user):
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

    rows = endpoints.sip_query_all(
        f"SELECT id, source, destination FROM `{RECORDING_TABLE}` ORDER BY recorded_at DESC, id DESC"
    )
    records = "".join(
        f'<tr><td>{h(recording_timestamp(row["id"]))}</td><td>{h(row["source"])}</td><td>{h(row["destination"])}</td>'
        f'<td><audio controls preload="none" src="/call-recordings/{h(row["id"])}.wav"></audio></td></tr>'
        for row in rows
    )
    body = (
        '<h1>Call Recordings</h1><div class="recordings-table"><table>'
        '<thead><tr><th>Timestamp</th><th>Source</th><th>Destination</th><th>Recording</th></tr></thead>'
        f'<tbody>{records or "<tr><td colspan=4>No call recordings found.</td></tr>"}</tbody></table></div>'
    )
    style = """
    .recordings-table{overflow:auto;border:1px solid #8885;border-radius:12px}
    .recordings-table table{width:100%;border-collapse:collapse;text-align:left}
    .recordings-table th,.recordings-table td{padding:10px 14px;border-bottom:1px solid #8884}
    .recordings-table th{background:#8882;text-transform:uppercase;font-size:.8em}
    .recordings-table td:first-child{white-space:nowrap}
    .recordings-table tr:last-child td{border-bottom:0}
    .recordings-table audio{height:32px;max-width:100%}
    """
    return legacy_page("Call Recordings", legacy_user_context(user), "call-recordings", style, body)
