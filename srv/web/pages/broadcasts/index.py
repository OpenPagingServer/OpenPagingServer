from datetime import datetime, timedelta

from flask import Response, jsonify

from active_broadcast_store import (
    GROUP_DELIVERY_PREFIX,
    broadcast_waiting_for_delivery,
    fetch_active_broadcast,
    list_active_broadcasts,
    mark_active_broadcast_delivery,
    request_active_broadcast_stop,
)
from urllib.parse import quote

from group_features import fetch_group_rows, record_is_bell, record_is_immediate, record_is_livepage, selected_group_ids
from sip import night_ringer
from srv.web.app import *
from srv.web import scheduled_broadcasts
from srv.web.schedule_picker import PICKER_STYLE, PICKER_SCRIPT, schedule_dialog, scheduled_time
from srv.web.pages.dashboard import (
    DASHBOARD_STYLE, MARKDOWN_STYLESHEET, broadcast_cards,
    broadcast_cards_response, broadcast_cards_script,
)


BROADCASTS_STYLE = r"""
.header-actions{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;flex-wrap:wrap;}
.broadcast-management-actions{justify-content:flex-end;}
.page-header h1{margin:0;font-weight:400;color:#202124;}
.broadcast-tabs{display:flex;gap:4px;overflow-x:auto;border-bottom:1px solid #8885;margin-bottom:18px;}
.broadcast-tabs a{flex:0 0 auto;padding:10px 14px;border-bottom:2px solid transparent;color:inherit;text-decoration:none;white-space:nowrap;}
.broadcast-tabs a:hover{background:#8881;}
.broadcast-tabs a[aria-current=page]{border-bottom-color:var(--ops-accent);font-weight:600;}
#content:has(.broadcast-received-empty){display:flex;flex-direction:column;}
.broadcast-received:has(.broadcast-received-empty){flex:1;display:flex;flex-direction:column;}
.broadcast-received #dash-messages:has(.broadcast-received-empty){flex:1;display:grid;place-items:center;text-align:center;padding:24px 16px;}
.broadcast-received-empty{color:#202124;}
.broadcast-received-empty i{font-size:clamp(3.5rem,9vw,5rem);}
.broadcast-received-empty h1{margin:12px 0 0;}
.broadcast-management-hint{margin:0 0 12px;text-align:left;}
.broadcast-expired-filter{display:flex;align-items:center;gap:8px;margin:0 0 12px;}
.broadcast-expired-filter input{width:18px;height:18px;accent-color:var(--ops-accent);}
@media(prefers-color-scheme:dark){.broadcast-received-empty{color:#FFF;}}
.dropdown{position:relative;display:inline-block;}
.dropbtn{background:none;border:none;font-size:1.2em;cursor:pointer;color:#777;padding:5px 10px;}
.dropbtn:hover,.dropbtn:focus{background:transparent;color:#555;}
.dropdown-content{display:none;position:absolute;right:0;min-width:170px;background:#F9F9F9;border:1px solid #E0E0E0;border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,0.16);z-index:10;padding:6px 0;}
.dropdown-content.open{display:block;}
.menu-action{display:flex;align-items:center;gap:8px;width:100%;border:none;background:transparent;color:#202124;padding:10px 14px;cursor:pointer;font:inherit;text-align:left;}
.menu-action:hover{background:#F1F3F4;}
.broadcast-table{border:1px solid #E0E0E0;border-radius:12px;background:#FFF;overflow:hidden;}
.broadcast-head,.broadcast-row{display:grid;grid-template-columns:minmax(240px,1.8fr) minmax(90px,.55fr) minmax(160px,1fr) minmax(110px,.75fr) minmax(145px,.85fr) auto;gap:12px;align-items:start;padding:10px 14px;}
.broadcast-table.sent :is(.broadcast-head,.broadcast-row){grid-template-columns:minmax(220px,1.8fr) minmax(80px,.55fr) minmax(140px,1fr) minmax(135px,.85fr) auto;}
.broadcast-head{background:#F8F9FA;color:#5F6368;font-size:0.78em;font-weight:600;letter-spacing:.03em;text-transform:uppercase;}
.broadcast-row{border-top:1px solid #ECEFF1;}
.broadcast-row.emergency{box-shadow:inset 4px 0 0 #C62828;}
.broadcast-row.live{box-shadow:inset 4px 0 0 var(--ops-accent);}
.broadcast-primary{min-width:0;}
.broadcast-title{font-weight:500;color:#202124;line-height:1.28;overflow-wrap:anywhere;font-size:0.97em;}
.broadcast-subtitle{margin-top:2px;color:#5F6368;font-size:0.86em;line-height:1.34;white-space:pre-wrap;}
.broadcast-cell{min-width:0;color:#202124;line-height:1.32;overflow-wrap:anywhere;font-size:0.92em;}
.broadcast-cell.muted{color:#5F6368;}
.broadcast-actions{display:flex;gap:6px;justify-content:flex-end;flex-wrap:wrap;align-self:center;}
.btn-secondary,.btn-danger{display:inline-flex;align-items:center;justify-content:center;gap:6px;border-radius:9px;padding:7px 10px;font:inherit;font-size:0.9em;cursor:pointer;text-decoration:none;}
.btn-secondary{background:#FFF;color:#374151;border:1px solid #D1D5DB;}
.btn-danger{background:#C62828;color:#FFF;border:1px solid #C62828;}
.btn-secondary:hover{background:#F9FAFB;border-color:#C5CAD0;}
.btn-danger:hover{background:#B71C1C;border-color:#B71C1C;}
.empty-state{padding:22px 16px;color:#5F6368;}
.empty-state strong{display:block;margin-bottom:6px;color:#202124;font-weight:500;}
@media(max-width:1100px){
  .broadcast-head{display:none;}
  .broadcast-row,.broadcast-table.sent .broadcast-row{grid-template-columns:1fr;gap:10px;}
  .broadcast-cell[data-label]::before,.broadcast-actions[data-label]::before{
    content:attr(data-label);
    display:block;
    margin-bottom:4px;
    color:#5F6368;
    font-size:0.8em;
    font-weight:600;
    letter-spacing:.03em;
    text-transform:uppercase;
  }
  .broadcast-actions{justify-content:flex-start;}
}
@media(prefers-color-scheme:dark){
  .page-header h1,.broadcast-title,.broadcast-cell,.empty-state strong{color:#EDEDED;}
  .dropbtn{color:#BBB;}
  .dropbtn:hover,.dropbtn:focus{background:transparent;color:#E5E7EB;}
  .dropdown-content{background:#252525;border-color:#333;}
  .menu-action{color:#E5E7EB;}
  .menu-action:hover{background:#303030;}
  .broadcast-table{background:#1E1E1E;border-color:#333;}
  .broadcast-head{background:#202124;color:#BBB;}
  .broadcast-row{border-top-color:#333;background:#1E1E1E;}
  .broadcast-subtitle,.broadcast-cell.muted{color:#BBB;}
  .btn-secondary{background:#252525;color:#E5E7EB;border-color:#444;}
  .btn-secondary:hover{background:#303030;border-color:#555;}
  .btn-danger{background:#C62828;color:#FFF;border-color:#C62828;}
  .btn-danger:hover{background:#8E1E1E;border-color:#8E1E1E;}
  .empty-state{color:#BBB;}
}
"""

BROADCAST_STALE_SECONDS = 600
RECENT_FINISHED_SECONDS = 120


def parse_record_datetime(value):
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone().replace(tzinfo=None)
        return parsed
    except ValueError:
        return None


def broadcast_is_stale(record, seconds=BROADCAST_STALE_SECONDS):
    issued = parse_record_datetime((record or {}).get("issued"))
    if issued is None:
        return False
    return issued < (datetime.now() - timedelta(seconds=max(1, int(seconds))))


def broadcast_is_recent(record, seconds=RECENT_FINISHED_SECONDS):
    issued = parse_record_datetime((record or {}).get("issued"))
    if issued is None:
        return False
    return issued >= (datetime.now() - timedelta(seconds=max(1, int(seconds))))


def delivery_is_broadcasting(record):
    delivery = str((record or {}).get("delivery") or "").strip().lower()
    if delivery in {"sent", "complete", "completed", "done"}:
        return False
    if broadcast_is_stale(record) and (delivery == "pending" or delivery.startswith("sending") or delivery == "live"):
        return False
    if record_is_livepage(record):
        return delivery in {"live", "pending"} or delivery.startswith("sending")
    return delivery == "pending" or delivery.startswith("sending")


def recently_finished_record(record, seconds=RECENT_FINISHED_SECONDS):
    delivery = str((record or {}).get("delivery") or "").strip().lower()
    if delivery_is_broadcasting(record):
        return False
    if record_is_livepage(record) or record_is_bell(record):
        return False
    if delivery == "stopped":
        return broadcast_is_recent(record, seconds)
    return False


def is_visible_record(record):
    if not record or record.get("monitor_child") or record.get("delivery_parent_id"):
        return False
    delivery = str((record or {}).get("delivery") or "").strip().lower()
    if delivery in {"expired", "failed"}:
        return False
    broadcasting = delivery_is_broadcasting(record)
    if record_is_livepage(record):
        return broadcasting
    if record_is_bell(record):
        return broadcasting
    if record_is_immediate(record) and not broadcasting:
        return False
    if delivery == "cancelled":
        return False
    if delivery == "stopped":
        return recently_finished_record(record)
    return True


def delivery_state_label(record):
    delivery = str((record or {}).get("delivery") or "").strip().lower()
    broadcasting = delivery_is_broadcasting(record)
    if record_is_livepage(record):
        return ""
    if record_is_bell(record):
        return "Broadcasting" if broadcasting else "Stopped"
    if delivery == "stopped":
        return "Stopped"
    if broadcasting and broadcast_waiting_for_delivery(record):
        return "Queued"
    if broadcasting and delivery.startswith(GROUP_DELIVERY_PREFIX):
        return "Delivering by group"
    if broadcasting and (delivery == "pending" or delivery.startswith("sending")):
        return "Broadcasting"
    return "In effect"


def kind_label(record):
    runtime_kind = str((record or {}).get("runtime_kind") or "").strip().lower()
    if runtime_kind == "linein":
        return "Sound card Line-in"
    if runtime_kind == "multicast_linein":
        return "Multicast Line-in"
    if runtime_kind == "night_ringer":
        return "Night Ringer"
    if record_is_livepage(record):
        return "Page"
    if record_is_bell(record):
        return "Bell"
    type_value = str((record or {}).get("type") or "").strip()
    mapping = {
        "Page": "Page",
        "AudioMessage": "Audio Message",
        "TextMessage": "Visual Message",
        "Text+AudioMessage": "Audio + Visual Message",
    }
    return mapping.get(type_value, type_value or "Broadcast")


def priority_badge(record):
    priority = str((record or {}).get("priority") or "Normal").strip()
    if priority.lower() == "normal":
        return ""
    return priority


def title_label(record):
    if str((record or {}).get("runtime_kind") or "").strip().lower() in {"linein", "multicast_linein", "night_ringer"}:
        return str(record.get("name") or "Broadcast").strip()
    if record_is_livepage(record):
        return "Page"
    return str(record.get("name") or kind_label(record) or "Broadcast").strip()


def sender_label(record):
    sender = str((record or {}).get("sender") or "").strip()
    runtime_kind = str((record or {}).get("runtime_kind") or "").strip().lower()
    if runtime_kind == "linein":
        return sender or "Sound card"
    if runtime_kind == "multicast_linein":
        return sender or "Multicast RTP"
    if runtime_kind == night_ringer.RUNTIME_KIND:
        return night_ringer.sender_name(str(record.get("name") or "").strip() or sender)
    if record_is_bell(record) and sender.lower() == "belld":
        return ""
    return sender or "System"


def groups_label(record, group_rows):
    if str((record or {}).get("groups") or "").strip() == "0":
        return ", ".join(row.get("name") or row.get("id") or "" for row in group_rows if row.get("name") or row.get("id")) or "All recipients"
    wanted = [part.strip() for part in str((record or {}).get("groups") or "").split(".") if part.strip()]
    by_id = {str(row.get("id") or ""): row for row in group_rows}
    labels = []
    for group_id in wanted:
        row = by_id.get(group_id)
        labels.append((row or {}).get("name") or group_id)
    return ", ".join(labels) if labels else "No recipients"


def can_stop_record(record):
    return delivery_is_broadcasting(record)


def can_expire_record(record):
    if record_is_livepage(record) or record_is_bell(record) or record_is_immediate(record):
        return False
    if delivery_is_broadcasting(record):
        return False
    tokens = [token.strip().lower() for token in str((record or {}).get("expires_rule") or "").split("|") if token.strip()]
    return "manual" in tokens or not tokens


def snapshots_with_children():
    snapshots = list_active_broadcasts(limit=500)
    by_parent = {}
    for record in snapshots:
        source_id = str(record.get("source_broadcast_id") or "").strip()
        if source_id:
            by_parent.setdefault(source_id, []).append(record)
    return snapshots, by_parent


def broadcast_sort_rank(record):
    if delivery_is_broadcasting(record):
        return 0
    if recently_finished_record(record):
        return 2
    return 1


def expirable_visible_broadcast_ids():
    snapshots, _by_parent = snapshots_with_children()
    visible = [record for record in snapshots if is_visible_record(record)]
    related = []
    for record in visible:
        if not can_expire_record(record):
            continue
        for token in cascade_related_ids(record.get("id")):
            if token not in related:
                related.append(token)
    return related


def broadcast_matches_scope(record, cursor, allowed_groups, allowed_templates):
    if allowed_groups is not None:
        group_ids = selected_group_ids(record.get("groups"), cursor=cursor)
        if not any(str(group_id).strip() in allowed_groups for group_id in group_ids):
            return False
    template_id = str(record.get("template_id") or "").strip()
    return not template_id or allowed_templates is None or template_id in allowed_templates


def visible_records_for_user(user, cursor):
    snapshots, _by_parent = snapshots_with_children()
    allowed_groups = accessible_group_ids_for_user(user)
    allowed_templates = accessible_message_ids_for_user(user)
    visible = [
        record for record in snapshots
        if is_visible_record(record) and broadcast_matches_scope(record, cursor, allowed_groups, allowed_templates)
    ]
    visible.sort(key=lambda item: parse_record_datetime(item.get("issued")) or datetime.min, reverse=True)
    visible.sort(key=broadcast_sort_rank)
    return visible


def sent_broadcast_records(user, *, include_expired=False):
    ensure_message_vendor_schema()
    owned = query_all(
        "SELECT * FROM broadcasts WHERE sender_user_id=%s ORDER BY issued DESC LIMIT 500",
        (user["id"],),
    )
    active = {str(record["id"]): record for record in list_active_broadcasts(limit=1000)
              if str(record.get("sender_user_id") or "") == str(user["id"])}
    records = [dict(active.get(str(record["id"]), record), sender_can_expire=str(record["id"]) in active)
               for record in owned]
    if not include_expired:
        records = [
            record for record in records
            if str(record.get("delivery") or "").strip().lower() != "expired"
            and (
                record.get("sender_can_expire")
                or str(record.get("delivery") or "").strip().lower() in {"failed", "cancelled", "stopped"}
            )
        ]
    return records


def render_broadcast_list(user, *, sent=False, include_expired=False, scheduled_tab=False, can_manage=False, can_send=False):
    conn = db()
    try:
        with conn.cursor() as cur:
            group_rows = fetch_group_rows(cur)
            scheduled = []
            visible = []
            if scheduled_tab:
                scheduled = scheduled_broadcasts.visible(
                    user, cur, can_manage, can_send, broadcast_matches_scope,
                )
            elif sent:
                visible = sent_broadcast_records(user, include_expired=include_expired)
            else:
                visible = visible_records_for_user(user, cur)
    finally:
        conn.close()
    group_rows = filter_group_rows_for_user(user, group_rows)
    sender_head = "" if sent else "<div>Sender</div>"
    table_class = "broadcast-table sent" if sent else "broadcast-table"
    policies = settings()
    allow_stop = not sent or policies.get("allow_senders_stop_broadcasts") == "1"
    empty_label = "No sent broadcasts." if sent else "No active broadcasts."
    date_label = "Scheduled for" if scheduled_tab else "Started"
    if scheduled_tab:
        empty_label = "No scheduled broadcasts."
    manual_expirable_count = sum(1 for record in visible if can_expire_record(record))
    has_non_manual_visible = any(not can_expire_record(record) for record in visible)
    table_meta = (
        f'data-expire-all-count="{manual_expirable_count}" '
        f'data-expire-all-has-non-manual="{"1" if has_non_manual_visible else "0"}"'
    )
    rows = [
        f"""<div class="{table_class}" {table_meta}>
<div class="broadcast-head">
    <div>Broadcast</div>
    <div>Type</div>
    <div>Recipients</div>
    {sender_head}
    <div>{date_label}</div>
    <div>Actions</div>
</div>"""
    ]
    if not visible and not scheduled:
        rows.append(f'<div class="empty-state"><strong>{empty_label}</strong></div>')
    for record in scheduled:
        sender_cell = "" if sent else f'<div class="broadcast-cell" data-label="Sender">{h(sender_label(record))}</div>'
        label = "Failed to send" if record["schedule_failed"] else "Scheduled"
        action = "Dismiss" if record["schedule_failed"] else "Cancel"
        when = locale_datetime_text(record["scheduled_at"], seconds=False)
        reschedule = ""
        if not record["schedule_failed"] and policies.get("enable_scheduled_broadcasts", "1") == "1":
            original = record["scheduled_at"].isoformat(timespec="minutes")
            reschedule = (f'<button type="button" class="btn-secondary" aria-haspopup="dialog" '
                          f'data-reschedule="{h(record["id"])}" data-when="{original}">Reschedule</button>')
        rows.append(f"""<div class="broadcast-row">
    <div class="broadcast-primary">
        <div class="broadcast-title">{h(title_label(record))}</div>
        <div class="broadcast-subtitle"><i class="fa-regular fa-clock" aria-hidden="true"></i> {label}</div>
    </div>
    <div class="broadcast-cell muted" data-label="Type">{h(kind_label(record))}</div>
    <div class="broadcast-cell" data-label="Recipients">{h(groups_label(record, group_rows))}</div>
    {sender_cell}
    <div class="broadcast-cell muted" data-label="Scheduled for">{h(when)}</div>
    <div class="broadcast-actions" data-label="Actions">
        {reschedule}
        <button type="button" class="btn-secondary" onclick="performBroadcastAction('cancel_schedule', '{h(record["id"])}')">{action}</button>
    </div>
</div>""")
    for record in visible:
        title = title_label(record)
        can_expire = record["sender_can_expire"] if sent else can_expire_record(record)
        row_classes = ["broadcast-row"]
        if record_is_livepage(record):
            row_classes.append("live")
        if str(record.get("priority") or "").strip().lower() == "emergency":
            row_classes.append("emergency")
        action_buttons = []
        if allow_stop and (not sent or record["sender_can_expire"]) and can_stop_record(record):
            action_buttons.append(
                f'<button type="button" class="btn-danger" onclick="performBroadcastAction(\'stop\', \'{h(record.get("id"))}\')"><i class="fa-solid fa-stop"></i> Stop</button>'
            )
        if can_expire:
            action_buttons.append(
                f'<button type="button" class="btn-secondary" onclick="performBroadcastAction(\'expire\', \'{h(record.get("id"))}\')"><i class="fa-solid fa-clock-rotate-left"></i> Expire</button>'
            )
        report_url = "/broadcasts/" + quote(str(record["id"]), safe="") + "/collected-data"
        action_buttons.append(
            f'<a class="ops-engage-button" href="{h(report_url)}"><i class="fa-solid fa-chart-pie" aria-hidden="true"></i> Collected data</a>'
        )
        sender_cell = "" if sent else f'<div class="broadcast-cell" data-label="Sender">{h(sender_label(record))}</div>'
        short_message = str(record.get("shortmessage") or "").strip()
        subtitle_parts = []
        state_text = delivery_state_label(record)
        if sent and not record["sender_can_expire"]:
            state_text = {"failed": "Failed", "cancelled": "Cancelled", "stopped": "Stopped"}.get(
                str(record.get("delivery") or "").lower(), "Expired"
            )
        priority_text = priority_badge(record)
        if state_text and not record_is_livepage(record):
            subtitle_parts.append(state_text)
        if priority_text:
            subtitle_parts.append(priority_text)
        if short_message and not record_is_livepage(record):
            subtitle_parts.append(short_message)
        subtitle = " | ".join(part for part in subtitle_parts if part)
        rows.append(
            f"""<div class="{' '.join(row_classes)}">
    <div class="broadcast-primary">
        <div class="broadcast-title">{h(title)}</div>
        {f'<div class="broadcast-subtitle">{h(subtitle)}</div>' if subtitle else ''}
    </div>
    <div class="broadcast-cell muted" data-label="Type">{h(kind_label(record))}</div>
    <div class="broadcast-cell" data-label="Recipients">{h(groups_label(record, group_rows))}</div>
    {sender_cell}
    <div class="broadcast-cell muted" data-label="Started">{h(locale_datetime_text(parse_record_datetime(record.get("issued"))) or record.get("issued") or "")}</div>
    <div class="broadcast-actions" data-label="Actions">
        {''.join(action_buttons)}
    </div>
</div>"""
        )
    rows.append("</div>")
    return "".join(rows)


def cascade_related_ids(broadcast_id):
    snapshots, by_parent = snapshots_with_children()
    related = [str(broadcast_id or "").strip()]
    for record in by_parent.get(str(broadcast_id or "").strip(), []):
        token = str(record.get("id") or "").strip()
        if token and token not in related:
            related.append(token)
    return [token for token in related if token]


def update_history_delivery(broadcast_ids, status):
    ids = [str(broadcast_id or "").strip() for broadcast_id in (broadcast_ids or []) if str(broadcast_id or "").strip()]
    if not ids:
        return
    for broadcast_id in ids:
        execute("UPDATE broadcasts SET delivery=%s WHERE id=%s", (status, broadcast_id))


def broadcasts_header(active, can_manage, can_send=False):
    tabs = [("received", "/broadcasts/", "Received broadcasts")]
    if can_send:
        tabs.append(("sent", "/broadcasts/?tab=sent", "Sent Broadcasts"))
    if can_send or can_manage:
        tabs.append(("scheduled", "/broadcasts/?tab=scheduled", "Scheduled Broadcasts"))
    if can_manage:
        tabs.extend([
            ("manage", "/broadcasts/?tab=manage", "Manage Active Broadcasts"),
            ("history", "/broadcasts/history", "Broadcast History"),
        ])
    links = []
    for key, href, label in tabs:
        current = ' aria-current="page"' if key == active else ""
        links.append(f'<a href="{h(href)}"{current}>{h(label)}</a>')
    return (
        '<div class="page-header header-actions"><h1>Broadcasts</h1></div>'
        f'<nav class="broadcast-tabs" aria-label="Broadcasts">{"".join(links)}</nav>'
    )


def handle_request():
    tab = request.args.get("tab", "received")
    sent = tab == "sent"
    scheduled_tab = tab == "scheduled"
    guest = not current_user() and guest_receiver_enabled()
    if guest:
        if request.method not in {"GET", "HEAD"} or tab in {"sent", "manage", "scheduled"} or request.args.get("fragment") == "1":
            abort(403)
        ctx = legacy_guest_context()
        user_id = GUEST_MEMBER_TOKEN
        can_manage = can_send = False
    else:
        user = require_user()
        if not isinstance(user, dict):
            return user
        user_id = user.get("id")
        ctx = legacy_user_context(user)
        can_manage = is_admin_user(user) or can_manage_broadcasts(user)
        can_send = can_send_messages(user)
    show_expired = sent and request.args.get("show_expired") == "1"
    can_view_tab = (can_send or can_manage) if scheduled_tab else (can_send if sent else can_manage)
    if request.method == "POST":
        if not can_view_tab:
            abort(403)
        if sent or scheduled_tab:
            expected = session.get("sent_broadcasts_csrf") or ""
            if not expected or not secrets.compare_digest(expected, request.headers.get("X-OPS-CSRF", "")):
                abort(403)
        action = str(request.form.get("action") or "").strip().lower()
        broadcast_id = str(request.form.get("broadcast_id") or "").strip()
        if not action:
            return jsonify(ok=False, error="Missing action."), 400
        if scheduled_tab:
            if action not in {"cancel_schedule", "reschedule"}:
                return jsonify(ok=False, error="Unknown action."), 400
            when = None
            if action == "reschedule":
                if settings().get("enable_scheduled_broadcasts", "1") != "1":
                    abort(403)
                try:
                    when = scheduled_time(request.form)
                except (ValueError, OverflowError, OSError):
                    return jsonify(ok=False, error="Choose a valid future date and time."), 400
            if not scheduled_broadcasts.change_schedule(
                user, broadcast_id, can_manage, can_send, broadcast_matches_scope, when, request.form.get("original"),
            ):
                if when:
                    return jsonify(ok=False, error="The schedule changed or is no longer available. Reopen it to try again."), 409
                return jsonify(ok=False, error="This broadcast is no longer scheduled."), 409
            return jsonify(ok=True)
        if sent:
            record = fetch_active_broadcast(broadcast_id)
            if not record or str(record.get("sender_user_id") or "") != str(user["id"]):
                abort(404)
            if action not in {"stop", "expire"}:
                return jsonify(ok=False, error="Unknown action."), 400
            if action == "stop" and settings().get("allow_senders_stop_broadcasts") != "1":
                abort(403)
            if action == "stop" and not can_stop_record(record):
                return jsonify(ok=False, error="This broadcast is no longer playing."), 409
            visible_lookup = {broadcast_id: record}
        else:
            conn = db()
            try:
                with conn.cursor() as cur:
                    visible_lookup = {
                        str(record.get("id") or "").strip(): record
                        for record in visible_records_for_user(user, cur)
                    }
            finally:
                conn.close()
        if action == "expire_all":
            visible = list(visible_lookup.values())
            if not visible:
                return jsonify(ok=True, count=0)
            related_ids = []
            history_expire_ids = []
            for record in visible:
                if not can_expire_record(record):
                    continue
                record_related = cascade_related_ids(record.get("id"))
                for token in record_related:
                    if token not in related_ids:
                        related_ids.append(token)
                    if token not in history_expire_ids:
                        history_expire_ids.append(token)
            for token in related_ids:
                mark_active_broadcast_delivery(token, "expired")
            update_history_delivery(history_expire_ids, "expired")
            return jsonify(ok=True, count=len(history_expire_ids), expired=len(history_expire_ids))
        if not broadcast_id:
            return jsonify(ok=False, error="Missing broadcast_id."), 400
        if broadcast_id not in visible_lookup:
            return jsonify(ok=False, error="Broadcast not found."), 404
        related_ids = cascade_related_ids(broadcast_id)
        record = visible_lookup.get(broadcast_id) or fetch_active_broadcast(broadcast_id)
        if action == "stop":
            for token in related_ids:
                request_active_broadcast_stop(token)
            if record and (record_is_livepage(record) or record_is_bell(record)):
                for token in related_ids:
                    mark_active_broadcast_delivery(token, "stopped")
            return jsonify(ok=True)
        if action == "expire":
            if not record or (not sent and not can_expire_record(record)):
                return jsonify(ok=False, error="This broadcast cannot be expired right now."), 400
            for token in related_ids:
                mark_active_broadcast_delivery(token, "expired")
            update_history_delivery(related_ids, "expired")
            return jsonify(ok=True)
        return jsonify(ok=False, error="Unknown action."), 400

    list_options = dict(
        sent=sent, include_expired=show_expired, scheduled_tab=scheduled_tab, can_manage=can_manage, can_send=can_send,
    )
    if request.args.get("fragment") == "1":
        if not can_view_tab:
            abort(403)
        return Response(render_broadcast_list(user, **list_options), mimetype="text/html")

    if tab not in ("sent", "manage", "scheduled"):
        empty_html = (
            '<div class="broadcast-received-empty"><i class="fa-solid fa-check" aria-hidden="true"></i>'
            '<h1>You have no broadcasts</h1></div>'
        )
        cards, digest = broadcast_cards(user_id, empty_html=empty_html, received=True)
        if request.args.get("poll") == "1":
            return broadcast_cards_response(cards, digest)
        management_hint = (
            '<p class="broadcast-management-hint"><em>To view and manage all active broadcasts for all recipients, go to '
            '<a href="/broadcasts/?tab=manage">Manage Active Broadcasts</a>.</em></p>'
            if can_manage else ""
        )
        content = broadcasts_header("received", can_manage, can_send) + f"""
<section class="broadcast-received" aria-label="Received broadcasts">
    {management_hint}
    <div id="dash-messages">{cards}</div>
</section>"""
        return legacy_page(
            "Broadcasts", ctx, "broadcasts", BROADCASTS_STYLE + DASHBOARD_STYLE, content,
            broadcast_cards_script(digest, "/broadcasts/", guest=guest), MARKDOWN_STYLESHEET,
        )

    if not can_view_tab:
        abort(403)
    title = {"sent": "Sent Broadcasts", "manage": "Manage Active Broadcasts", "scheduled": "Scheduled Broadcasts"}[tab]
    csrf = session.setdefault("sent_broadcasts_csrf", secrets.token_urlsafe(32))
    menu = """<div class="header-actions broadcast-management-actions">
    <div class="dropdown">
        <button type="button" class="dropbtn" onclick="event.stopPropagation(); toggleBroadcastMenu(this);" aria-label="Broadcast actions"><i class="fa-solid fa-ellipsis-vertical"></i></button>
        <div class="dropdown-content">
            <button type="button" class="menu-action" onclick="performBroadcastAction('expire_all')"><i class="fa-solid fa-clock-rotate-left"></i> Expire All</button>
        </div>
    </div>
</div>""" if tab == "manage" else ""
    expired_filter = f"""<form class="broadcast-expired-filter" method="get" action="/broadcasts/">
    <input type="hidden" name="tab" value="sent">
    <label><input type="checkbox" name="show_expired" value="1"{" checked" if show_expired else ""} onchange="this.form.submit()"> Show expired broadcasts</label>
</form>""" if sent else ""
    content = broadcasts_header(tab, can_manage, can_send) + f"""<section aria-label="{title}">
{menu}{expired_filter}<div id="broadcastListRoot">{render_broadcast_list(user, **list_options)}</div></section>{schedule_dialog()}"""
    management_path = "/broadcasts/?tab=" + tab + ("&show_expired=1" if show_expired else "")
    script = f"const broadcastManagementPath = {json.dumps(management_path)}; const broadcastManagementCsrf = {json.dumps(csrf)};" + r"""
function toggleBroadcastMenu(button) {
  document.querySelectorAll('.dropdown-content.open').forEach(function(menu) {
    if (menu !== button.nextElementSibling) menu.classList.remove('open');
  });
  var menu = button && button.nextElementSibling;
  if (menu) menu.classList.toggle('open');
}
document.addEventListener('click', function(event) {
  document.querySelectorAll('.dropdown-content.open').forEach(function(menu) {
    if (!menu.contains(event.target) && !(menu.previousElementSibling && menu.previousElementSibling.contains(event.target))) {
      menu.classList.remove('open');
    }
  });
});
async function refreshBroadcasts() {
  try {
    const response = await fetch(broadcastManagementPath + '&fragment=1', { headers: { 'X-Requested-With': 'XMLHttpRequest' } });
    if (!response.ok) throw new Error('Request failed');
    document.getElementById('broadcastListRoot').innerHTML = await response.text();
  } catch (_error) {}
}
function expireAllPromptMessage() {
  var table = document.querySelector('#broadcastListRoot .broadcast-table');
  var lines = ['Expire all broadcasts?'];
  if (table && table.getAttribute('data-expire-all-has-non-manual') === '1') {
    lines.push('', 'Only manually expirable messages will be expired.');
  }
  return lines.join('\n');
}
async function performBroadcastAction(action, broadcastId, fields = {}) {
  try {
    document.querySelectorAll('.dropdown-content.open').forEach(function(menu) { menu.classList.remove('open'); });
    if (action === 'expire_all' && !window.confirm(expireAllPromptMessage())) {
      return;
    }
    const params = new URLSearchParams({ action, ...fields });
    if (broadcastId) params.set('broadcast_id', broadcastId);
    const response = await fetch(broadcastManagementPath, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-Requested-With': 'XMLHttpRequest', 'X-OPS-CSRF': broadcastManagementCsrf },
      body: params
    });
    const payload = await response.json();
    if (!response.ok || !payload.ok) {
      alert(payload && payload.error ? payload.error : 'Action failed.');
      return;
    }
    await refreshBroadcasts();
    return true;
  } catch (_error) {
    alert('Action failed.');
  }
}
setInterval(refreshBroadcasts, 2000);
"""
    return legacy_page(
        title, ctx, "broadcasts", BROADCASTS_STYLE + PICKER_STYLE, content, script, PICKER_SCRIPT,
    )
