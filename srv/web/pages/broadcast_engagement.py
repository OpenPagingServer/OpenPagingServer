
import csv
import io
import json
from collections import Counter
from datetime import datetime
from urllib.parse import quote

from flask import Response, abort, jsonify, request, session

from active_broadcast_store import fetch_active_broadcast
from group_features import fetch_group_rows
from markdown_it import MarkdownIt
from srv.broadcast_engagement import (
    activity_for, broadcast_form, ensure_schema, is_audio_only, response_count, update_activity,
)
from srv.web.app import (
    can_manage_broadcasts, can_send_messages, db, demo_mode_active, filter_group_rows_for_user, h, is_admin_user,
    legacy_page, legacy_user_context, locale_datetime_text, query_all, query_one, require_desktop_client,
    require_user, settings, user_in_broadcast,
)


_response_markdown = MarkdownIt("commonmark", {"html": False, "breaks": True}).disable("image")


def actions_html(record, state, received=False):
    bid = h(record["id"])
    form = broadcast_form(record)
    acknowledged = bool(state.get("acknowledged_at"))
    if acknowledged and received:
        button = '<button type="button" class="ops-engage-button" data-engage="unread">Mark as unread</button>'
    elif not acknowledged and (not is_audio_only(record) or form.get("required")):
        button = '<button type="button" class="ops-engage-button" data-engage="acknowledge"><i class="fa-solid fa-check" aria-hidden="true"></i> Acknowledge</button>'
    else:
        button = ""
    if form:
        button += '<button type="button" class="ops-engage-button ops-respond" data-engage="respond">RESPOND</button>'
    return f'<div class="ops-engage-actions" data-engage-id="{bid}">{button}</div>' if button else ""


def _email_response(record):
    from srv.email_delivery import MAIL_WORKER, enabled, new_message, send_messages

    config = settings()
    owner = record.get("sender_user_id")
    if not owner or demo_mode_active() or not enabled(config):
        return
    sender = query_one("SELECT email FROM users WHERE id=%s", (owner,))
    if sender and sender.get("email"):
        title = str(record.get("name") or "Broadcast").replace("\n", " ").replace("\r", " ")
        message = new_message(config, sender["email"], "Response collected",
                              f"A recipient submitted a response to {title}. Open Broadcasts â†’ Sent Broadcasts â†’ Collected data to view it.")
        MAIL_WORKER.submit(send_messages, config, [message])


def recipient(bid, desktop=False):
    user = require_desktop_client() if desktop else require_user()
    if not isinstance(user, dict):
        return user
    user_id = user.get("id")
    if not str(user_id).isdigit():
        abort(403)
    record = fetch_active_broadcast(bid)
    if not record or not user_in_broadcast(user_id, record):
        abort(404)
    form = broadcast_form(record)
    activity_id = record.get("source_broadcast_id") or bid
    if request.method == "GET":
        import secrets

        state = activity_for([activity_id], user_id).get(activity_id, {})
        count = response_count(activity_id, user_id) if form else 0
        return jsonify(
            form=form, acknowledged=bool(state.get("acknowledged_at")),
            count=count, required=bool(form.get("required") and not count),
            csrf="" if desktop else session.setdefault("broadcast_engagement_csrf", secrets.token_urlsafe(32)),
        )
    if not desktop:
        import secrets

        expected = session.get("broadcast_engagement_csrf")
        if not expected or not secrets.compare_digest(expected, request.headers.get("X-OPS-CSRF", "")):
            abort(403)
    if (request.content_length or 0) > 1200000:
        return jsonify(error="This response is too large."), 413
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("action") not in ("acknowledge", "seen", "unread", "respond"):
        return jsonify(error="Choose a valid action."), 400
    action = data["action"]
    if action == "acknowledge" and is_audio_only(record) and not form.get("required"):
        action = "seen"
    try:
        complete = update_activity(activity_id, user_id, action, form, data.get("answers"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 422
    if not complete:
        return jsonify(error="Respond to acknowledge this broadcast.", required=True), 409
    if action == "respond" and form.get("notify"):
        try:
            _email_response(record)
        except Exception:
            from flask import current_app

            current_app.logger.exception("Could not queue response email for %s", bid)
    return jsonify(
        ok=True,
        acknowledged=action == "acknowledge" or (action == "respond" and bool(form.get("required"))),
        message=form.get("success", "") if action == "respond" else "",
    )


def _report_record(user, bid):
    from srv.web.app import accessible_group_ids_for_user, accessible_message_ids_for_user
    from group_features import selected_group_ids

    record = fetch_active_broadcast(bid) or query_one("SELECT * FROM broadcasts WHERE id=%s", (bid,))
    if not record:
        abort(404)
    if can_send_messages(user) and str(user.get("id")) == str(record.get("sender_user_id") or ""):
        return record
    if not (is_admin_user(user) or can_manage_broadcasts(user)):
        abort(404)
    allowed_groups = accessible_group_ids_for_user(user)
    allowed_templates = accessible_message_ids_for_user(user)
    template = str(record.get("template_id") or "")
    if allowed_templates is not None and template and template not in allowed_templates:
        abort(404)
    if allowed_groups is not None:
        conn = db()
        try:
            with conn.cursor() as cursor:
                if not any(str(group) in allowed_groups for group in selected_group_ids(record.get("groups"), cursor=cursor)):
                    abort(404)
        finally:
            conn.close()
    return record


def _person(row):
    return row.get("display_name") or row.get("username") or f'User {row["user_id"]}'


def _cell(value):
    if isinstance(value, list):
        value = ", ".join(value)
    value = str(value or "")
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def _recipient_label(record, user):
    conn = db()
    try:
        with conn.cursor() as cursor:
            groups = filter_group_rows_for_user(user, fetch_group_rows(cursor))
    finally:
        conn.close()
    raw_groups = str(record.get("groups") or "").strip()
    if raw_groups == "0":
        return ", ".join(row.get("name") or row.get("id") or "" for row in groups
                         if row.get("name") or row.get("id")) or "All recipients"
    by_id = {str(row.get("id") or ""): row for row in groups}
    labels = [
        (by_id.get(group_id) or {}).get("name") or group_id
        for group_id in (part.strip() for part in raw_groups.split("."))
        if group_id.strip()
    ]
    return ", ".join(labels) if labels else "No recipients"


def _sent_at_text(value):
    sent_at = value
    if not isinstance(sent_at, datetime):
        try:
            sent_at = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return str(value or "Unknown")
    return locale_datetime_text(sent_at) or str(value or "Unknown")


def collected(bid):
    user = require_user()
    if not isinstance(user, dict):
        return user
    record = _report_record(user, bid)
    ensure_schema()
    response_form = broadcast_form(record)
    responses_enabled = bool(response_form.get("enabled"))
    questions = response_form.get("questions", [])
    activity = query_all("""
        SELECT a.user_id, a.seen_at, a.acknowledged_at, a.last_acknowledged_at, u.username, u.display_name
        FROM broadcast_recipient_activity a LEFT JOIN users u ON a.user_id=u.id
        WHERE a.broadcast_id=%s AND (a.seen_at IS NOT NULL OR a.last_acknowledged_at IS NOT NULL)
        ORDER BY a.acknowledged_at DESC, a.seen_at DESC
        """, (bid,))
    responses = query_all("""
        SELECT r.user_id, r.submitted_at, r.answers, u.username, u.display_name
        FROM broadcast_recipient_responses r LEFT JOIN users u ON r.user_id=u.id
        WHERE r.broadcast_id=%s ORDER BY r.id DESC
        """, (bid,))
    for row in responses:
        row["answers"] = json.loads(row["answers"])
    if request.args.get("format") == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Recipient", "Submitted at", "Last acknowledged at", *(_cell(q["label"]) for q in questions)])
        by_user = {row["user_id"]: row for row in activity}
        for row in responses:
            ack = by_user.get(row["user_id"], {}).get("last_acknowledged_at")
            writer.writerow([_cell(_person(row)), row["submitted_at"], ack or "",
                             *(_cell(row["answers"].get(q["id"])) for q in questions)])
        responders = {row["user_id"] for row in responses}
        for row in activity:
            if row["user_id"] not in responders:
                writer.writerow([_cell(_person(row)), "", row["last_acknowledged_at"] or "", *("" for _ in questions)])
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="collected-broadcast-data.csv"',
                                 "Cache-Control": "no-store"})
    ack_count = sum(bool(row["last_acknowledged_at"]) for row in activity)
    stats = []
    for question in questions:
        if question["options"]:
            counts = Counter()
            for row in responses:
                answer = row["answers"].get(question["id"])
                counts.update(answer if isinstance(answer, list) else ([answer] if answer else []))
            bars = "".join(
                f'<div class="ops-chart-row"><span>{h(option)}</span><meter min="0" max="{max(1, len(responses))}" value="{counts[option]}"></meter><strong>{counts[option]}</strong></div>'
                for option in question["options"]
            )
            stats.append(f'<section class="ops-report-card"><h3>{h(question["label"])}</h3>{bars}</section>')
    acknowledged = "".join(
        f'<tr><td>{h(_person(row))}</td><td>{h(row["last_acknowledged_at"] or "â€”")}</td><td>{h(row["seen_at"] or "â€”")}</td><td>{"Acknowledged" if row["acknowledged_at"] else "Unread" if not row["seen_at"] else "Seen"}</td></tr>'
        for row in activity
    )
    answer_rows = []
    for row in responses:
        values = []
        for q in questions:
            text = row["answers"].get(q["id"]) or ""
            rendered = _response_markdown.render(text) if q["type"] == "long" else h(", ".join(text) if isinstance(text, list) else text)
            values.append(f'<td class="markdown-body">{rendered}</td>')
        answer_rows.append(f'<tr><td>{h(_person(row))}</td><td>{h(row["submitted_at"])}</td>{"".join(values)}</tr>')
    response_section = f"""<section class="ops-report-card"><h2>Responses</h2><div class="ops-report-table">
    <table><thead><tr><th>Recipient</th><th>Submitted at</th>{''.join(f'<th>{h(q["label"])}</th>' for q in questions)}</tr></thead>
    <tbody>{''.join(answer_rows)}</tbody></table></div>{'' if responses else '<p>No responses collected yet.</p>'}</section>""" if responses_enabled else ""
    response_count = f"<p>{len(responses)} responses</p>" if responses_enabled else ""
    content = f"""
    <header class="ops-report-header">
    <a class="ops-engage-button" href="/broadcasts/?tab=sent"><i class="fa-solid fa-arrow-left" aria-hidden="true"></i> Back to Sent Broadcasts</a>
    <div><h1>Collected data</h1><p>{h(record.get('name') or 'Broadcast')} sent to {h(_recipient_label(record, user))} at {h(_sent_at_text(record.get('issued')))}</p></div>
    <a class="ops-engage-button" href="?format=csv"><i class="fa-solid fa-download" aria-hidden="true"></i> Export CSV</a></header>
    <div class="ops-report-grid">
    <section class="ops-report-card ops-chart-summary">
      <div class="ops-donut" role="img" aria-label="{ack_count} of {len(activity)} tracked recipients acknowledged" style="--percentage:{ack_count * 100 / max(1, len(activity)):.1f}%"></div>
      <div><h3>{ack_count} acknowledgements</h3><p>{len(activity)} recipients with recorded activity</p>{response_count}</div>
    </section>{''.join(stats)}</div>
    <section class="ops-report-card"><h2>Recipient activity</h2><div class="ops-report-table">
    <table><thead><tr><th>Recipient</th><th>Last acknowledged at</th><th>Seen at</th><th>Status</th></tr></thead><tbody>{acknowledged}</tbody></table>
    </div>{'' if activity else '<p>No activity recorded yet.</p>'}</section>
    {response_section}"""
    response = legacy_page("Collected data", legacy_user_context(user), "broadcasts", "", content, "")
    response.headers["Cache-Control"] = "private, no-store"
    return response


def notifications():
    user = require_user(json_errors=True)
    if not isinstance(user, dict):
        return user
    ensure_schema()
    after = request.args.get("after", default=0, type=int)
    rows = query_all("""
        SELECT r.id, r.broadcast_id, b.name FROM broadcast_recipient_responses r
        JOIN broadcasts b ON r.broadcast_id=b.id
        WHERE b.sender_user_id=%s AND r.notify_sender=1 AND r.id>%s
        ORDER BY r.id LIMIT 25
        """, (user["id"], max(0, after)))
    return jsonify(notifications=[dict(id=str(row["id"]), text=f'Response collected for {row["name"] or "a broadcast"}',
                                      href=f'/broadcasts/{quote(row["broadcast_id"], safe="")}/collected-data') for row in rows])
