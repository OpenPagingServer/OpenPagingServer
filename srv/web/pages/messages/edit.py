from srv.broadcast_engagement import form_value
from srv.system_messages import PANIC_MESSAGE_SETTING, load_panic_message
from srv.web.app import *
from srv.web.font_support import normalize_message_font
from srv.web.pages.messages.recipients import recipient_groups
from srv.web.pages.messages.form_common import (
    MARKDOWN_ASSETS,
    long_message_editor_html,
    MESSAGE_FORM_SCRIPT,
    MESSAGE_FORM_STYLE,
    audio_transfer_html,
    message_icon_field_html,
    message_image_field_html,
    resolve_message_image_value,
    resolve_message_icon_value,
    message_color_picker_html,
    message_expiration_field_html,
    message_expiration_from_form,
    message_variable_field_html,
    message_variable_guide_html,
    message_multiline_text,
    public_message_fields_html,
    public_message_from_form,
    message_font_field_html,
    vendor_specific_editor_html,
    vendor_specific_from_form,
)

def handle_request():
    user = require_non_receiver()
    if not isinstance(user, dict):
        return user
    ctx = legacy_user_context(user)
    if not can_edit_messages(user):
        abort(403)
    system_message = request.values.get("system", "")
    if system_message and not is_admin_user(user):
        abort(403)
    if system_message and system_message != "panic":
        abort(404)
    if demo_mode_enabled():
        return demo_mode_iframe_html("messages")

    msgid = request.values.get("msgid", "")
    if system_message:
        with db() as conn, conn.cursor() as cur:
            row = load_panic_message(cur)
        columns = row.keys()
        title = "Edit Panic Button"
        identity_field = '<input type="hidden" name="system" value="panic">'
    else:
        ensure_message_vendor_schema()
        if not re.fullmatch(r"\d+", str(msgid or "")):
            abort(400)
        row = query_one("SELECT * FROM messages WHERE messageid=%s LIMIT 1", (msgid,))
        if not row:
            abort(404)
        if not user_can_access_message(user, msgid):
            abort(403)
        columns = table_columns("messages")
        title = "Edit Message"
        identity_field = f'<input type="hidden" name="msgid" value="{h(msgid)}">'
    message_type = str(row.get("type") or "")
    unified = bool(system_message) or message_type in {"text", "audio", "text+audio", ""}
    show_visual = unified or message_type in {"liveaudio+text"}
    show_audio = unified
    error = ""

    if request.method == "POST":
        try:
            updates = {}
            name = request.form.get("name", "").strip()
            if not name:
                raise RuntimeError("Name is required.")
            if "name" in columns:
                updates["name"] = name
            audio_value = ":".join([v.strip() for v in request.form.getlist("audio_files[]") if v.strip()]) if show_audio else str(row.get("audio") or "")
            shortmessage = request.form.get("shortmessage", "") if show_visual else str(row.get("shortmessage") or "")
            longmessage = message_multiline_text(request.form.get("longmessage", "")) if show_visual else str(row.get("longmessage") or "")
            has_audio = bool(audio_value)
            image = str(row.get("image") or "")
            if show_visual and "image" in columns:
                image = resolve_message_image_value(request.form.get("image", image), image)
                updates["image"] = image
            has_text = bool(shortmessage.strip() or longmessage.strip() or image)
            if unified and not has_audio and not has_text:
                raise RuntimeError("Enter a message or add audio or an image.")
            if show_visual:
                if "shortmessage" in columns:
                    updates["shortmessage"] = shortmessage
                if "longmessage" in columns:
                    updates["longmessage"] = longmessage
                if "public_message" in columns:
                    updates["public_message"] = public_message_from_form(request.form, row.get("public_message"))
                if "color" in columns:
                    color = request.form.get("color", "").strip().lstrip("#").upper()
                    if color and not re.fullmatch(r"[A-F0-9]{6}", color):
                        raise RuntimeError("Color must be a 6 character hex value.")
                    updates["color"] = color
                if "icon" in columns:
                    updates["icon"] = resolve_message_icon_value(request.form.get("icon", ""), row.get("icon", ""))
            if show_visual and "font" in columns:
                updates["font"] = normalize_message_font(request.form.get("font", ""))
            if show_audio and "audio" in columns:
                updates["audio"] = audio_value
            if unified and "type" in columns:
                updates["type"] = "text+audio" if (has_audio and has_text) else ("audio" if has_audio else "text")
            if "expires" in columns:
                updates["expires"] = message_expiration_from_form(request.form)
            if "priority" in columns:
                updates["priority"] = request.form.get("priority", "Normal")
            if "vendor_specific" in columns:
                updates["vendor_specific"] = vendor_specific_from_form(request.form, row.get("vendor_specific"))
            if "response_form" in columns:
                updates["response_form"] = form_value(request.form, row.get("response_form"))
            if system_message:
                save_setting(PANIC_MESSAGE_SETTING, json.dumps(updates, ensure_ascii=False), "Panic button message template")
            elif updates:
                execute(
                    f"UPDATE messages SET {', '.join('`'+k+'`=%s' for k in updates)} WHERE messageid=%s",
                    tuple(updates.values()) + (msgid,),
                )
            return redirect("/messages/")
        except Exception as exc:
            error = str(exc)
            row.update(request.form.to_dict())
            if show_audio:
                row["audio"] = ":".join(value.strip() for value in request.form.getlist("audio_files[]") if value.strip())

    selected_audio = [item for item in str(row.get("audio") or "").split(":") if item.strip()]
    expiration_messages = filter_message_rows_for_user(
        user,
        query_all("SELECT messageid, name FROM messages ORDER BY name ASC, messageid ASC") if system_message else query_all(
            "SELECT messageid, name FROM messages WHERE messageid <> %s ORDER BY name ASC, messageid ASC",
            (msgid,),
        ),
    )
    color_value = str(row.get("color") or "").strip().lstrip("#").upper()
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    audio_html = ""
    if show_audio:
        audio_help = '<p class="help-text">Optional. If you only add audio, this is saved as an audio message. If you only enter text, it is saved as a visual message. Adding both saves an audio &amp; visual message.</p>' if unified else ""
        audio_html = f"""
            <div id="audio-fields" class="form-group">
                <label class="main-label">Audio</label>
                {audio_help}
                {audio_transfer_html(audio_files(), selected_audio)}
            </div>"""
    visual_html = ""
    if show_visual:
        visual_html = f"""
{message_variable_field_html(
    "shortmessage",
    "Short Message",
    f'<input type="text" name="shortmessage" id="shortmessage" class="form-control" value="{h(row.get("shortmessage"))}">',
    "Enter the short text message. Usually shown on previews and on wall-mounted devices. This should be brief. You can use variables.",
)}
{message_variable_field_html(
    "longmessage",
    "Long Message",
    long_message_editor_html(row.get("longmessage")),
    'Enter the long text message. Usually shown on apps, and in a "more details" section. This should contain as much information as a user would need to know about the situation or incident associated with the message.',
)}
{message_icon_field_html(row.get("icon") or "")}
{message_image_field_html(row.get("image") or "")}
{message_font_field_html(row.get("font") or "")}
                <div class="form-group">
                    <label class="main-label" for="colorHex">Color</label>
                    <p class="help-text">Certain endpoints can show a color-coded message.</p>
                    {message_color_picker_html(color_value)}
                </div>"""
    message_sections = f'<div class="message-main-section">{audio_html}{visual_html}</div>' if audio_html or visual_html else ""
    if show_visual:
        message_sections += public_message_fields_html(
            row.get("public_message"), form=request.form if request.method == "POST" else None, shared_audio=show_audio,
        )
    vendor_specific_html = vendor_specific_editor_html(
        row.get("vendor_specific") or "",
        message=row,
        context={"mode": "message_edit", "message_id": msgid} if not system_message else {"mode": "message_edit"},
    )
    content = f"""    <div class="header-actions">
        <h1>{title}</h1>
    </div>

    <div class="info-card">
        {error_html}
        <form method="POST">
            {identity_field}

            <div class="form-group">
                <label class="main-label" for="name">Name</label>
                <p class="help-text">Enter the name of the message. It will be shown in the interface, and may show up on certain endpoints.</p>
                <input type="text" name="name" id="name" class="form-control" value="{h(row.get("name"))}" required>
            </div>

            {message_sections}

            {message_expiration_field_html(expiration_messages, row.get("expires") or "manual")}

            <div class="form-group">
                <label class="main-label" for="priority">Priority</label>
                <select name="priority" id="priority" class="form-control">
                    <option value="Low"{" selected" if str(row.get("priority") or "Normal") == "Low" else ""}>Low</option>
                    <option value="Normal"{" selected" if str(row.get("priority") or "Normal") == "Normal" else ""}>Normal</option>
                    <option value="High"{" selected" if str(row.get("priority") or "Normal") == "High" else ""}>High</option>
                    <option value="Emergency"{" selected" if str(row.get("priority") or "Normal") == "Emergency" else ""}>Emergency</option>
                </select>
            </div>

            {vendor_specific_html}
            <section class="ops-response-editor" data-response-editor>
                <input type="hidden" name="response_form" value="{h(request.form.get('response_form', row.get('response_form')) or '{}')}">
            </section>

            <div class="form-actions message-send-actions">
                <button type="submit" class="btn-send">Save Message</button>
                <a href="/messages/" class="btn-cancel">Cancel</a>
            </div>
        </form>
    </div>
{message_variable_guide_html(recipient_groups=recipient_groups(user)) if (show_visual or show_audio) else ""}"""
    return legacy_page(title, ctx, "messages", MESSAGE_FORM_STYLE, content, MESSAGE_FORM_SCRIPT, MARKDOWN_ASSETS + '<link rel="stylesheet" href="/assets/message-send-actions.css">')
