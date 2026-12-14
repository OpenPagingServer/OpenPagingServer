from srv.web.app import *
from broadcasts import fetch_template, template_broadcast_values
from srv.web.pages.messages.navigation import message_return_path, message_url
from srv.web.pages.messages.recipients import recipient_groups
from srv.web.pages.messages.review import load_review, start_review

SEND_STYLE = r"""
body, html { margin:0; padding:0; font-family:var(--ops-ui-font, "Tahoma",sans-serif); font-weight:300; background-color:#FFF; height:100%; }
#sidebar { width:220px; background-color:var(--ops-accent); color:#FFF; height:100vh; position:fixed; top:0; left:0; display:flex; flex-direction:column; box-shadow:2px 0 8px rgba(0,0,0,0.2); transition:transform 0.3s ease; z-index:1200; }
@media (max-width:767px){ #sidebar{ transform:translateX(-100%); } #sidebar.open{ transform:translateX(0); } }
#sidebar h2 { text-align:center; padding:20px 0; margin:0; font-weight:500; background-color:var(--ops-accent-hover); font-size:1.2em; color:#FFF; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#FFF; padding:12px 20px; display:block; border-bottom:1px solid rgba(255,255,255,0.1); text-decoration:none; transition:background 0.3s; font-size:0.9em; text-align:left; box-sizing:border-box; }
#sidebar a i,.logout-btn i,.logout-btn-mobile i,.admin-only i { margin-right:8px; width:20px; }
#sidebar a:hover,#sidebar a.active{ background-color:var(--ops-accent-hover); }
.logout-btn{ background-color:#C62828; border:none; cursor:pointer; margin-top:auto; transition:background-color 0.3s; }
.logout-btn-mobile{ background-color:#C62828; border:none; cursor:pointer; transition:background-color 0.3s; display:none; }
@media(max-width:767px){ .logout-btn{ display:none; } .logout-btn-mobile{ display:block; } }
#mobile-header{ display:none; background-color:var(--ops-accent-hover); color:#FFF; padding:calc(12px + env(safe-area-inset-top)) 16px 12px 16px; align-items:center; justify-content:space-between; position:fixed; top:0; left:0; right:0; z-index:1100; }
#mobile-header h2{ margin:0; font-size:1.1em; font-weight:400; color:#FFF; }
#mobile-header .hamburger{ font-size:1.5em; cursor:pointer; }
@media(max-width:767px){ #mobile-header{ display:flex; } }
#overlay{ display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.3); z-index:900; }
#overlay.active{ display:block; }
#content{ margin-left:220px; padding:24px; height:100vh; overflow-y:auto; width:calc(100% - 220px); box-sizing:border-box; transition:margin-left 0.3s ease; }
@media(max-width:767px){ #content{ margin-left:0; width:100%; padding-top:70px; } }
#content h1{ font-weight:400; }
.info-card{ background:#FFF; padding:16px; border:1px solid #EEE; border-radius:8px; box-shadow:0 2px 4px rgba(0,0,0,0.1); margin-bottom:16px; }
.info-row { display:flex; justify-content:space-between; padding:10px 0; border-bottom:1px solid #f0f0f0; align-items: center; }
.info-row:last-child { border-bottom:none; }
.info-label { font-weight:500; color:#555; }
.md-checkbox-container { display:flex; align-items:center; position:relative; cursor:pointer; font-size:14px; font-weight:500; color:#555; user-select:none; width:100%; padding: 5px 0; }
.md-checkbox-container input { position:absolute; opacity:0; cursor:pointer; height:0; width:0; }
.md-checkmark { position:relative; display:inline-block; height:20px; width:20px; background-color:#fff; border:2px solid #5f6368; border-radius:2px; margin-right:12px; transition:all 0.2s; }
.md-checkbox-container:hover input ~ .md-checkmark { border-color:#202124; }
.md-checkbox-container input:checked ~ .md-checkmark { background-color:var(--ops-accent); border-color:var(--ops-accent); }
.md-checkmark:after { content:""; position:absolute; display:none; left:6px; top:2px; width:4px; height:10px; border:solid white; border-width:0 2px 2px 0; transform:rotate(45deg); }
.md-checkbox-container input:checked ~ .md-checkmark:after { display:block; }
.md-checkbox-container input:disabled ~ .md-checkmark { border-color:#dadce0; background-color:#f1f3f4; cursor:not-allowed; }
.md-checkbox-container input:disabled ~ .text { color:#9aa0a6; cursor:not-allowed; }
.recipient-note { color:#777; font-size:0.9em; margin-left:auto; white-space:nowrap; }
.recipient-row.unavailable { opacity:0.58; }
.recipient-row.unavailable .md-checkbox-container { cursor:not-allowed; }
.recipient-row.unavailable .md-checkmark { border-color:#BDBDBD; background:#F5F5F5; }
@media(prefers-color-scheme:dark){
body,html{ background-color:#121212; color:#E0E0E0; }
#sidebar{ background-color:#424242; }
#sidebar h2{ background-color:#303030; color:#FFF; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#E0E0E0; }
#sidebar a.active,#sidebar a:hover{ background-color:#505050; }
#mobile-header{ background-color:#424242; }
#content{ background-color:#121212; }
.info-card{ border:1px solid #333; background-color:#1E1E1E; }
.info-row { border-bottom:1px solid #333; }
.md-checkbox-container { color:#BBB; }
.md-checkmark { border-color:#9AA0A6; background-color:#1E1E1E; }
.md-checkbox-container:hover input ~ .md-checkmark { border-color:#E8EAED; }
.md-checkbox-container input:checked ~ .md-checkmark { background-color:var(--ops-accent); border-color:var(--ops-accent); }
.md-checkmark:after { border-color:#1E1E1E; }
.md-checkbox-container input:disabled ~ .md-checkmark { border-color:#5F6368; background-color:#3C4043; }
.md-checkbox-container input:disabled ~ .text { color:#5F6368; }
.recipient-note { color:#9E9E9E; }
.recipient-row.unavailable .md-checkmark { border-color:#555; background:#2A2A2A; }
}
.header-actions { display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px; }
"""

SEND_SCRIPT = r"""
const sendAll = document.getElementById('send_all');
if (sendAll) {
    sendAll.addEventListener('change', function() {
        var isChecked = this.checked;
        var checkboxes = document.querySelectorAll('.group-checkbox');
        checkboxes.forEach(function(checkbox) {
            checkbox.disabled = isChecked || checkbox.dataset.unavailable === '1';
            if (isChecked) checkbox.checked = false;
        });
    });
    if (sendAll.checked) sendAll.dispatchEvent(new Event('change'));
}
"""


def handle_request():
    user = require_non_receiver()
    if not isinstance(user, dict):
        return user
    if not can_send_messages(user):
        abort(403)
    ctx = legacy_user_context(user)
    disable_all_recipients = all_recipients_disabled(ctx.get("settings"))
    return_path = message_return_path()
    msgid = request.values.get("msgid", "")
    conn = db()
    try:
        with conn.cursor() as cursor:
            msg = fetch_template(cursor, msgid)
    finally:
        conn.close()
    if not msg:
        return redirect(return_path)
    if not user_can_access_message(user, msgid):
        abort(403)
    groups = recipient_groups(user)
    allowed_group_ids = {str(group["id"]) for group in groups}
    selected = []
    select_all = False
    error = ""
    if request.method == "POST":
        select_all = bool(request.form.get("send_all")) and not disable_all_recipients
        requested = list(dict.fromkeys(request.form.getlist("groups[]")))
        selected = [group for group in requested if group in allowed_group_ids]
        if select_all:
            selected = [str(group["id"]) for group in groups] or ["0"]
        if not select_all and len(selected) != len(requested):
            error = "Some recipient groups are unavailable. Review your selection."
        elif not selected:
            error = "Select at least one recipient group."
        else:
            values = template_broadcast_values(msg)
            values["sender"] = user.get("username") or session.get("username") or "User"
            return start_review(user, values, selected, send_all=select_all, return_path=return_path)
    else:
        draft_token = request.args.get("draft") or request.args.get("review")
        review = load_review(user, draft_token) if draft_token else None
        if review and str(review["record"].get("template_id")) == msgid:
            selected = review["groups"]
            return_path = message_return_path(review.get("returnto", return_path))
            select_all = (
                not disable_all_recipients and review.get("send_all", selected == ["0"])
                and set(selected) == (allowed_group_ids or {"0"})
            )

    endpoint_data = endpoint_ipc("LIST_ENDPOINTS")
    endpoint_error = None if endpoint_data.get("ok", True) else endpoint_data.get("error") or "Endpoint manager returned an error."
    endpoint_availability = endpoint_availability_map(endpoint_data)
    all_unavailable = endpoint_error is None and not any_recipient_available(endpoint_availability)
    all_disabled = " disabled" if all_unavailable else ""
    all_row_cls = " recipient-row unavailable" if all_unavailable else ""
    all_note = '<span class="recipient-note">No available recipients</span>' if all_unavailable else ""
    all_recipient_row = "" if disable_all_recipients else f"""            <div class="info-row{all_row_cls}">
                <label class="md-checkbox-container">
                    <input type="checkbox" name="send_all" id="send_all" value="1"{all_disabled}{" checked" if select_all else ""}>
                    <span class="md-checkmark"></span>
                    <span class="text" style="font-weight: bold; color: var(--ops-accent);">All Recipients</span>
                    {all_note}
                </label>
            </div>
"""
    if groups:
        group_rows = []
        for group in groups:
            recipients = list(group_member_tokens(group.get("members")))
            available = sum(1 for member in recipients if group_member_available(member, endpoint_availability))
            has_available = endpoint_error is not None or available > 0
            row_cls = "" if has_available else " unavailable"
            disabled = "" if has_available else " disabled"
            unavailable_data = "0" if has_available else "1"
            note = "" if has_available else '<span class="recipient-note">No available recipients</span>'
            group_rows.append(
                f"""                    <div class="info-row recipient-row{row_cls}">
                        <label class="md-checkbox-container">
                            <input type="checkbox" name="groups[]" value="{h(group.get("id"))}" class="group-checkbox" data-unavailable="{unavailable_data}"{disabled}{" checked" if has_available and str(group["id"]) in selected else ""}>
                            <span class="md-checkmark"></span>
                            <span class="text">{h(group.get("name"))}</span>
                            {note}
                        </label>
                    </div>"""
            )
        group_html = "\n".join(group_rows)
    else:
        group_html = '                <div class="info-row"><span class="info-label" style="color:#777;">No groups available.</span></div>'
    error_html = f'<p role="alert">{h(error)}</p>' if error else ""
    content = f"""    <div class="header-actions">
        <h1>Sending {h(msg.get("name"))}</h1>
    </div>
    {error_html}

    <form action="{h(message_url("/messages/send", return_path))}" method="POST" id="sendForm">
        <input type="hidden" name="msgid" value="{h(msgid)}">
        <div class="info-card">
{all_recipient_row}
{group_html}

            <div class="info-row message-send-actions" style="margin-top: 20px; justify-content: flex-end; gap: 15px; border-bottom: none;">
                <a href="{h(return_path)}" class="btn-cancel">Cancel</a>
                <button type="submit" class="btn-send"><i class="fa-solid fa-eye" style="margin-right:8px;"></i> Review</button>
            </div>
        </div>
    </form>"""
    return legacy_page(
        f"Sending {msg.get('name')}", ctx, "messages", SEND_STYLE, content, SEND_SCRIPT,
        extra_after='<link rel="stylesheet" href="/assets/message-send-actions.css">',
    )
