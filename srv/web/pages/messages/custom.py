from srv.broadcast_engagement import form_value
from srv.web.app import *
from srv.web.font_support import normalize_message_font
from srv.web.pages.messages.navigation import message_return_path, message_url
from srv.web.pages.messages.recipients import recipient_groups
from srv.web.pages.messages.review import load_review, start_review
from srv.web.pages.messages.form_common import (
    MARKDOWN_ASSETS,
    long_message_editor_html,
    MESSAGE_FORM_SCRIPT,
    MESSAGE_FORM_STYLE,
    audio_transfer_html,
    message_expiration_field_html,
    message_expiration_from_form,
    message_icon_field_html,
    message_image_field_html,
    resolve_message_image_value,
    message_variable_field_html,
    message_variable_guide_html,
    message_multiline_text,
    message_font_field_html,
    resolve_message_icon_value,
    vendor_specific_editor_html,
    vendor_specific_from_form,
)

CUSTOM_EXTRA_STYLE = r"""
.md-checkbox-container input:disabled ~ .text{color:#9aa0a6;cursor:not-allowed;}
.recipient-note{color:#777;font-size:0.9em;margin-left:auto;white-space:nowrap;}
.recipient-row.unavailable{opacity:0.58;}
.recipient-row.unavailable .md-checkbox-container{cursor:not-allowed;}
.recipient-row.unavailable .md-checkmark{border-color:#BDBDBD;background:#F5F5F5;}
.btn-send{background:#2E7D32;color:#FFF;border:none;padding:10px 16px;border-radius:6px;font-size:14px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;}
.btn-send:hover{background:#1B5E20;}
.btn-cancel{color:#777;text-decoration:none;}
.custom-form-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px;}
@media(prefers-color-scheme:dark){
    .recipient-note{color:#9E9E9E;}
    .recipient-row.unavailable .md-checkmark{border-color:#555;background:#2A2A2A;}
    .btn-send{background:#81C784;color:#000;}
    .btn-send:hover{background:#66BB6A;}
}
"""

CUSTOM_SCRIPT = MESSAGE_FORM_SCRIPT + r"""
function toggleRecipients(){
    const allInput = document.getElementById('send_all');
    const all = !!(allInput && allInput.checked);
    document.querySelectorAll('.group-checkbox').forEach(cb => {
        cb.disabled = all || cb.dataset.unavailable === '1';
        if (all) cb.checked = false;
    });
}
"""


def custom_form_state():
    return {
        "shortmessage": request.form.get("shortmessage", ""),
        "longmessage": message_multiline_text(request.form.get("longmessage", "")),
        "audio": [v.strip() for v in request.form.getlist("audio_files[]") if v.strip()],
        "groups": [str(group_id or "").strip() for group_id in request.form.getlist("groups[]") if str(group_id or "").strip()],
        "send_all": bool(request.form.get("send_all")),
        "color": str(request.form.get("color", "") or "").strip().lstrip("#").upper(),
        "icon": request.form.get("icon", ""),
        "image": request.form.get("image", ""),
        "priority": request.form.get("priority", "Normal"),
        "font": normalize_message_font(request.form.get("font", "")),
    }


def handle_request():
    user = require_non_receiver()
    if not isinstance(user, dict):
        return user
    if not can_send_messages(user):
        abort(403)
    return_path = message_return_path()
    ctx = legacy_user_context(user)
    disable_all_recipients = all_recipients_disabled(ctx.get("settings"))
    if demo_mode_enabled():
        return demo_mode_iframe_html("messages")
    ensure_message_vendor_schema()
    error = ""
    form_state = custom_form_state()
    expires_rule = "manual"
    vendor_specific = ""
    response_form = ""
    groups = recipient_groups(user)
    allowed_group_ids = {str(group["id"]) for group in groups}

    draft_token = request.args.get("draft") or request.args.get("review")
    if request.method == "GET" and draft_token:
        review = load_review(user, draft_token)
        if review and review["draft"] is not None:
            return_path = message_return_path(review.get("returnto", return_path))
            draft = review["draft"]
            form_state = draft["form"]
            expires_rule = draft["expires"]
            vendor_specific = draft["vendor_specific"]
            response_form = draft.get("response_form") or ""

    if request.method == "POST":
        audio_value = ":".join(form_state["audio"])
        shortmessage = form_state["shortmessage"]
        longmessage = form_state["longmessage"]
        has_audio = bool(audio_value)
        has_text = bool(shortmessage.strip() or longmessage.strip() or form_state["image"].strip())
        expires_rule = message_expiration_from_form(request.form)
        vendor_specific = vendor_specific_from_form(request.form)
        response_form = request.form.get("response_form") or ""
        selected = list(dict.fromkeys(form_state["groups"]))
        if form_state["send_all"] and not disable_all_recipients:
            selected = [str(group["id"]) for group in groups]
        if not has_audio and not has_text:
            error = "Enter a message or add audio or an image."
        elif not set(selected).issubset(allowed_group_ids):
            error = "Some recipient groups are unavailable. Review your selection."
        elif not selected:
            error = "Select at least one recipient group."
        if not error:
            try:
                icon = resolve_message_icon_value(form_state["icon"]) if has_text else ""
                image = resolve_message_image_value(form_state["image"])
                validated_response_form = form_value(request.form)
            except (RuntimeError, ValueError) as exc:
                error = str(exc)
        if not error:
            msg_type = "text+audio" if (has_audio and has_text) else ("audio" if has_audio else "text")
            return start_review(
                user,
                {
                    "name": "Custom message",
                    "shortmessage": shortmessage if has_text else "",
                    "longmessage": longmessage if has_text else "",
                    "icon": icon,
                    "color": form_state["color"] if has_text else "",
                    "font": form_state["font"] if has_text else "",
                    "image": image,
                    "audio": audio_value,
                    "sender": user.get("username") or session.get("username") or "User",
                    "priority": form_state["priority"],
                    "type": msg_type,
                    "expires": expires_rule,
                    "vendor_specific": vendor_specific,
                    "response_form": validated_response_form,
                },
                selected,
                send_all=form_state["send_all"] and not disable_all_recipients,
                return_path=return_path,
                draft={"form": form_state, "expires": expires_rule, "vendor_specific": vendor_specific, "response_form": response_form},
            )

    expiration_messages = filter_message_rows_for_user(
        user,
        query_all("SELECT messageid, name FROM messages ORDER BY name ASC, messageid ASC"),
    )
    endpoint_data = endpoint_ipc("LIST_ENDPOINTS")
    endpoint_error = None if endpoint_data.get("ok", True) else endpoint_data.get("error") or "Endpoint manager returned an error."
    endpoint_availability = endpoint_availability_map(endpoint_data)
    all_unavailable = endpoint_error is None and not any_recipient_available(endpoint_availability)
    all_disabled = " disabled" if all_unavailable else ""
    all_row_cls = " recipient-row unavailable" if all_unavailable else ""
    all_note = '<span class="recipient-note">No available recipients</span>' if all_unavailable else ""
    all_recipient_option = "" if disable_all_recipients else f"""                    <label class="md-checkbox-container">
                        <input type="checkbox" name="send_all" id="send_all" value="1" onchange="toggleRecipients()"{all_disabled}{' checked' if form_state["send_all"] else ''}>
                        <span class="md-checkmark"></span>
                        <span class="text" style="font-weight:bold;color:var(--ops-accent);">All Recipients</span>
                        {all_note}
                    </label>
"""
    selected_groups = set(form_state["groups"])
    if groups:
        group_rows = []
        for group in groups:
            recipients = list(group_member_tokens(group.get("members")))
            if "messages" in set(group.get("monitor_categories") or []):
                for member in group_member_tokens(group.get("monitor_members")):
                    if member not in recipients:
                        recipients.append(member)
            available = sum(1 for member in recipients if group_member_available(member, endpoint_availability))
            has_available = endpoint_error is not None or available > 0
            row_cls = "" if has_available else " unavailable"
            disabled = "" if has_available else " disabled"
            unavailable_data = "0" if has_available else "1"
            note = "" if has_available else '<span class="recipient-note">No available recipients</span>'
            group_rows.append(
                f"""                    <label class="md-checkbox-container recipient-row{row_cls}">
                        <input type="checkbox" name="groups[]" value="{h(group.get("id"))}" class="group-checkbox" data-unavailable="{unavailable_data}"{disabled}{' checked' if str(group.get("id") or '').strip() in selected_groups else ''}>
                        <span class="md-checkmark"></span>
                        <span class="text">{h(group.get("name"))}</span>
                        {note}
                    </label>"""
            )
        groups_html = "\n".join(group_rows)
    else:
        groups_html = '<p class="help-text">No groups are available.</p>'
    transfer = audio_transfer_html(audio_files(), form_state["audio"])
    vendor_specific_html = vendor_specific_editor_html(vendor_specific, context={"mode": "message_custom"})
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    variable_fields = (
        message_variable_field_html(
            "shortmessage",
            "Short Message",
            f'<input type="text" name="shortmessage" id="shortmessage" class="form-control" value="{h(form_state["shortmessage"])}">',
            "You can use variables here and they will resolve when the custom message is sent.",
        )
        + message_variable_field_html(
            "longmessage",
            "Long Message",
            long_message_editor_html(form_state["longmessage"]),
            "Use variables for timestamps, sender details, live API text, or the product name.",
        )
    )
    content = f"""    <div class="header-actions">
        <h1>Send Custom Message</h1>
    </div>
    <div class="info-card">
        {error_html}
        <form action="{h(message_url("/messages/custom", return_path))}" method="POST">
            <div class="form-group">
                <label class="main-label">Recipients</label>
                <div class="checkbox-row">
{all_recipient_option}
{groups_html}
                </div>
            </div>
            <div id="audio-fields" class="form-group">
                <label class="main-label">Audio</label>
                <p class="help-text">Optional. If you only add audio, an audio message is sent. If you only enter text, a visual message is sent. Adding both sends an audio &amp; visual message.</p>
                {transfer}
            </div>
            <div id="visual-fields">
{variable_fields}
{message_icon_field_html(form_state["icon"])}
{message_image_field_html(form_state["image"])}
{message_font_field_html(form_state["font"])}
                <div class="form-group">
                    <label class="main-label">Color</label>
                <div class="color-picker-container">
                    <input type="color" id="colorPicker" value="{h('#' + form_state["color"] if re.fullmatch(r'[A-F0-9]{6}', form_state['color']) else '#000000')}" class="color-picker-input">
                    <input type="text" name="color" id="colorHex" class="form-control" style="width:150px;" placeholder="000000" maxlength="6" value="{h(form_state["color"])}">
                </div>
            </div>
            </div>
            {message_expiration_field_html(expiration_messages, expires_rule)}
            <div class="form-group">
                <label class="main-label" for="priority">Priority</label>
                <select name="priority" id="priority" class="form-control">
                    <option value="Low"{' selected' if form_state["priority"] == 'Low' else ''}>Low</option>
                    <option value="Normal"{' selected' if form_state["priority"] == 'Normal' else ''}>Normal</option>
                    <option value="High"{' selected' if form_state["priority"] == 'High' else ''}>High</option>
                    <option value="Emergency"{' selected' if form_state["priority"] == 'Emergency' else ''}>Emergency</option>
                </select>
            </div>
            {vendor_specific_html}
            <section class="ops-response-editor" data-response-editor>
                <input type="hidden" name="response_form" value="{h(response_form or '{}')}">
            </section>
            <div class="custom-form-actions">
                <button type="submit" class="btn-send"><i class="fa-solid fa-eye" style="margin-right:8px;"></i> Review</button>
                <a href="{h(return_path)}" class="btn-cancel">Cancel</a>
            </div>
        </form>
    </div>
{message_variable_guide_html(recipient_groups=groups)}"""
    return legacy_page("Send Custom Message", ctx, "messages", MESSAGE_FORM_STYLE + CUSTOM_EXTRA_STYLE, content, CUSTOM_SCRIPT, MARKDOWN_ASSETS)
