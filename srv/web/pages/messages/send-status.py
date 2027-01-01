from srv.web.app import *
from active_broadcast_store import GROUP_DELIVERY_PREFIX, QUEUED_DELIVERY_PREFIX, RUNTIME_DIR, fetch_active_broadcast
from srv.web.pages.messages.navigation import message_return_path
from srv.web.pages.progress import ICON_SPINNER, SPINNER_STYLE

SEND_STATUS_KEY_RE = re.compile(r"^[A-Fa-f0-9]{16,64}$")

SEND_STATUS_STYLE = SPINNER_STYLE + r"""
.status-wrap{min-height:calc(100vh - 100px);display:flex;align-items:center;justify-content:center;}
.status-card{width:100%;max-width:520px;background:transparent;border:none;padding:40px 32px;text-align:center;}
.status-icon{width:72px;height:72px;margin:0 auto 20px auto;display:block;}
.status-title{font-size:1.25em;font-weight:500;margin:0 0 8px 0;color:#212121;}
.status-detail{color:#5F6368;font-size:0.95em;margin:0 0 24px 0;line-height:1.5;}
.status-actions{display:flex;align-items:center;justify-content:center;gap:12px;flex-wrap:wrap;}
.btn-return svg{width:20px;height:20px;fill:currentColor;flex:0 0 auto;}
@media(prefers-color-scheme:dark){
.status-title{color:#E0E0E0;}
.status-detail{color:#9E9E9E;}
.md-spinner circle{stroke:var(--ops-accent);}
}
"""

ICON_CLOCK = '<svg class="status-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="10" fill="#1976D2"/><path stroke="white" stroke-width="2" stroke-linecap="round" fill="none" d="M12 6v6l4 2"/></svg>'
ICON_SUCCESS = '<svg class="status-icon" viewBox="0 0 24 24"><path fill="#2E7D32" d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"/></svg>'
ICON_WARNING = '<svg class="status-icon" viewBox="0 0 24 24"><path fill="#F9A825" d="M1 21h22L12 2 1 21zm12-3h-2v-2h2v2zm0-4h-2v-4h2v4z"/></svg>'
ICON_ERROR = '<svg class="status-icon" viewBox="0 0 24 24"><path fill="#C62828" d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z"/></svg>'
ICON_RETURN = '<svg viewBox="0 0 24 24"><path d="M9 14l-4-4 4-4v3h7a4 4 0 0 1 4 4v5h-2v-5a2 2 0 0 0-2-2H9v3z"/></svg>'


def send_status_debug_path(key):
    return RUNTIME_DIR / f"send-debug-{str(key).lower()}.log"


def append_send_status_debug(key, text):
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with open(send_status_debug_path(key), "a", encoding="utf-8") as handle:
            handle.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except OSError:
        pass


def broadcast_delivery_record(broadcast_id):
    record = fetch_active_broadcast(broadcast_id)
    if record:
        return record
    row = query_one("SELECT id, delivery, groups FROM broadcasts WHERE id=%s LIMIT 1", (broadcast_id,))
    return row


def broadcast_recipient_report(record):
    report = {"unavailable": [], "endpoint_error": ""}
    endpoint_data = endpoint_ipc("LIST_ENDPOINTS")
    if not endpoint_data.get("ok", True):
        report["endpoint_error"] = str(endpoint_data.get("error") or "Endpoint manager returned an error.")
        return report
    availability = endpoint_availability_map(endpoint_data)
    group_ids = [part.strip() for part in str(record.get("groups") or "").split(".") if part.strip()]
    if not group_ids:
        return report
    if "0" in group_ids:
        rows = query_all("SELECT id, name, members FROM `groups`")
    else:
        placeholders = ",".join(["%s"] * len(group_ids))
        rows = query_all(f"SELECT id, name, members FROM `groups` WHERE id IN ({placeholders})", tuple(group_ids))
    seen = set()
    for row in rows:
        for member in group_member_tokens(row.get("members")):
            if member in seen:
                continue
            seen.add(member)
            if member == GUEST_MEMBER_TOKEN or is_desktop_member_token(member):
                continue
            if not group_member_available(member, availability):
                report["unavailable"].append(member)
    return report


def send_status_state(broadcast_id):
    record = broadcast_delivery_record(broadcast_id)
    if not record:
        return {"state": "failed", "detail": "The broadcast could not be found."}
    delivery = str(record.get("delivery") or "pending").lower()
    if delivery.startswith(QUEUED_DELIVERY_PREFIX):
        return {"state": "queued", "detail": "Waiting to send broadcast…"}
    if delivery.startswith(GROUP_DELIVERY_PREFIX):
        return {"state": "queued", "detail": "Delivering to recipient groups…"}
    if delivery == "pending":
        return {"state": "sending", "detail": ""}
    if delivery in {"expired", "cancelled"}:
        return {"state": "failed", "detail": "Delivery ended before the broadcast could be sent."}
    if delivery == "failed":
        append_send_status_debug(broadcast_id, f"delivery=failed record={json.dumps({k: str(v) for k, v in record.items() if k != 'payload'})}")
        return {"state": "failed", "detail": "The broadcast could not be delivered to any recipient."}
    report = broadcast_recipient_report(record)
    if report["endpoint_error"]:
        append_send_status_debug(
            broadcast_id,
            f"delivery={delivery} endpoint_error={report['endpoint_error']!r}",
        )
        return {"state": "partial", "detail": ""}
    if report["unavailable"]:
        count = len(report["unavailable"])
        noun = "recipient is" if count == 1 else "recipients are"
        append_send_status_debug(
            broadcast_id,
            f"delivery={delivery} unavailable_recipients={report['unavailable']}",
        )
        return {"state": "sent", "detail": f"{count} {noun} offline and cannot receive the broadcast"}
    return {"state": "sent", "detail": ""}


def handle_request():
    user = require_non_receiver()
    if not isinstance(user, dict):
        return user
    if not can_send_messages(user):
        abort(403)
    return_path = message_return_path()
    bid = str(request.args.get("bid") or "").strip()
    fail_key = str(request.args.get("fail") or "").strip()
    storage_full = bool(fail_key and not bid and request.args.get("storage") == "full")
    scheduled = request.args.get("scheduled", "")
    key = scheduled or bid or fail_key
    if not key or not SEND_STATUS_KEY_RE.fullmatch(key):
        return redirect(return_path)
    scheduled_text = ""
    if scheduled:
        row = query_one("SELECT send_at FROM scheduled_broadcasts WHERE id=%s AND sender_user_id=%s AND failed=0",
                        (scheduled, user["id"]))
        if not row:
            return redirect("/broadcasts/?tab=sent")
        scheduled_text = locale_datetime_text(row["send_at"], seconds=False) + " (server time)"
    if request.args.get("debug") == "1":
        if not APP_DEBUG:
            abort(404)
        path = send_status_debug_path(key)
        text = ""
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = "No debug log is available for this broadcast."
        return Response(text, mimetype="text/plain")
    if request.args.get("poll") == "1":
        if fail_key and not bid:
            result = {"state": "failed", "debug": APP_DEBUG}
            if storage_full:
                result["detail"] = (
                    "Server storage is full, so the broadcast could not be saved or sent. "
                    "Free up storage, then try again."
                )
            return jsonify(result)
        state = send_status_state(bid)
        state["debug"] = APP_DEBUG
        return jsonify(state)
    ctx = legacy_user_context(user)
    debug_url = f"/messages/send-status?{'bid=' + h(bid) if bid else 'fail=' + h(fail_key)}&debug=1"
    initial_failed = "true" if (fail_key and not bid) else "false"
    content = f"""{developer_mode_banner()}
    <div class="status-wrap">
    <div class="status-card">
        <div id="status-icon">{ICON_CLOCK if scheduled else ICON_SPINNER}</div>
        <p class="status-title" id="status-title">{"Broadcast Scheduled" if scheduled else "Sending broadcast..."}</p>
        <p class="status-detail" id="status-detail">{h("Server storage is full, so the broadcast could not be saved or sent. Free up storage, then try again." if storage_full else scheduled_text)}</p>
        <div class="status-actions message-send-actions" id="status-actions" style="display:none;">
            <a href="{h(return_path)}" class="btn-return" id="return-button">{ICON_RETURN} Return <span id="return-countdown">(15)</span></a>
            <a href="{debug_url}" target="_blank" class="btn-debug" id="debug-button" style="display:none;">Show Debug</a>
        </div>
    </div>
    </div>"""
    script = f"""
const ICONS = {{
    success: {json.dumps(ICON_SUCCESS)},
    partial: {json.dumps(ICON_WARNING)},
    failed: {json.dumps(ICON_ERROR)},
}};
const POLL_URL = "/messages/send-status?{('bid=' + h(bid)) if bid else ('fail=' + h(fail_key) + ('&storage=full' if storage_full else ''))}&poll=1";
const INITIAL_FAILED = {initial_failed};
let finished = false;
let polls = 0;
function finish(state, showDebug, detailText) {{
    if (finished) return;
    finished = true;
    const icon = document.getElementById('status-icon');
    const title = document.getElementById('status-title');
    const detail = document.getElementById('status-detail');
    if (state === 'scheduled') {{
        title.textContent = 'Broadcast Scheduled';
    }} else if (state === 'sent') {{
        icon.innerHTML = ICONS.success;
        title.textContent = 'Broadcast sent';
        if (detailText) detail.textContent = detailText;
    }} else if (state === 'partial') {{
        icon.innerHTML = ICONS.partial;
        title.textContent = 'Errors sending broadcast';
        detail.textContent = 'Some recipients may not have received it. Contact your system administrator for help.';
    }} else {{
        icon.innerHTML = ICONS.failed;
        title.textContent = 'Failed to send broadcast';
        detail.textContent = detailText || 'Contact your system administrator for help.';
    }}
    document.getElementById('status-actions').style.display = 'flex';
    if (showDebug && state !== 'sent') document.getElementById('debug-button').style.display = 'inline-flex';
    let remaining = 15;
    const countdown = document.getElementById('return-countdown');
    const timer = setInterval(function() {{
        remaining -= 1;
        countdown.textContent = '(' + remaining + ')';
        if (remaining <= 0) {{
            clearInterval(timer);
            window.location.href = document.getElementById('return-button').href;
        }}
    }}, 1000);
}}
function poll() {{
    if (finished) return;
    polls += 1;
    fetch(POLL_URL, {{credentials: 'same-origin'}})
        .then(function(resp) {{ return resp.json(); }})
        .then(function(data) {{
            if (data.state === 'queued') {{
                polls = 0;
                document.getElementById('status-title').textContent = data.detail;
                setTimeout(poll, 1000);
                return;
            }}
            if (data.state === 'sending') {{
                if (polls >= 90) {{ finish('failed', data.debug); return; }}
                setTimeout(poll, 1000);
                return;
            }}
            finish(data.state === 'sent' ? 'sent' : (data.state === 'partial' ? 'partial' : 'failed'), data.debug, data.detail);
        }})
        .catch(function() {{
            if (polls >= 90) {{ finish('failed', false); return; }}
            setTimeout(poll, 1500);
        }});
}}
if ({json.dumps(bool(scheduled))}) {{
    finish('scheduled', false);
}} else if (INITIAL_FAILED) {{
    fetch(POLL_URL, {{credentials: 'same-origin'}})
        .then(function(resp) {{ return resp.json(); }})
        .then(function(data) {{ finish('failed', data.debug); }})
        .catch(function() {{ finish('failed', false); }});
}} else {{
    setTimeout(poll, 700);
}}
"""
    return legacy_page("Broadcast Scheduled" if scheduled else "Sending Broadcast", ctx, "messages", SEND_STATUS_STYLE, content, script, '<link rel="stylesheet" href="/assets/message-send-actions.css">')
