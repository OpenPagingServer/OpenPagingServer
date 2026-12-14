import re

from flask import abort

from srv import plugin_audio, plugins
from srv.web.app import h
from tts import decode_silence_token, decode_tts_token
from srv.web.pages.messages.form_common import (
    audio_transfer_html,
    long_message_editor_html,
    message_icon_field_html,
    message_image_field_html,
    vendor_specific_editor_html,
    vendor_specific_from_form,
)


def submitted_message_fields(form):
    names = {"title": "name", "short": "shortmessage", "long": "longmessage",
             "icon": "icon", "image": "image", "color": "color",
             "priority": "priority", "expires": "expires_minutes"}
    fields = {key: form.get(name, "")[:4096] for key, name in names.items()}
    audio = form.getlist("audio_files[]")[:13]
    if sum(len(value.encode("utf-8")) for value in audio) > plugins.MAX_BROADCAST_AUDIO_BYTES:
        abort(400, "The broadcast audio sequence is too large.")
    fields["audio"] = audio
    existing_vendor = form.get("plugin_vendor_existing", "")
    if len(existing_vendor.encode("utf-8")) > plugins.MAX_BROADCAST_VENDOR_BYTES:
        abort(400, "Vendor Specific settings are too large.")
    vendor = vendor_specific_from_form(form, existing=existing_vendor)
    if len(vendor.encode("utf-8")) > plugins.MAX_BROADCAST_VENDOR_BYTES:
        abort(400, "Vendor Specific settings are too large.")
    fields["vendor_specific"] = vendor
    fields["enabled"] = "1" if form.get("dispatch_enabled") == "1" else "0"
    return fields


def render_message_action(action, package, csrf):
    items = action.get("fields")
    if not isinstance(items, list):
        return ""
    fields = {item["id"]: item for item in items[:16]
              if isinstance(item, dict) and isinstance(item.get("id"), str)}

    def value(key):
        raw = fields.get(key, {}).get("value")
        return raw if isinstance(raw, str) else ""

    def select(key, name, label):
        choices = fields.get(key, {}).get("options", [])
        options = "".join(
            f'<option value="{h(choice["value"])}"{" selected" if choice["value"] == value(key) else ""}>{h(choice["label"])}</option>'
            for choice in choices[:30] if isinstance(choice, dict) and isinstance(choice.get("value"), str)
            and isinstance(choice.get("label"), str)
        ) if isinstance(choices, list) else ""
        return (f'<div class="form-group"><label class="main-label" for="{name}">{label}</label>'
                f'<select class="form-control" id="{name}" name="{name}">{options}</select></div>')

    allowed_audio = plugins.broadcast_asset_names("audio")
    plugin_clips = {plugin_audio.CLIP_PREFIX + key: clip for key, clip in package.audio.items()}
    addon = ""
    clip_id = action.get("audio_clip")
    if isinstance(clip_id, str) and (clip := package.audio.get(clip_id)):
        token = h(plugin_audio.CLIP_PREFIX + clip_id)
        title = h("Add " + clip.label)
        icon = h(clip.icon or "file-audio")
        addon = (f'<button type="button" class="audio-block-header-button plugin-audio-button"'
                 f' onclick="addPluginAudioBlock(this)" data-clip="{token}" data-label="{h(clip.label)}" title="{title}" aria-label="{title}">'
                 f'<i class="fa-solid fa-{icon}" aria-hidden="true"></i><span>{title}</span></button>')
        variants = action.get("audio_options")
        if isinstance(variants, list):
            options = []
            for variant in variants[:16]:
                if not isinstance(variant, dict):
                    continue
                name, label = variant.get("clip"), variant.get("label")
                if isinstance(name, str) and name in package.audio and isinstance(label, str) and label.strip():
                    options.append(f'<option value="{h(plugin_audio.CLIP_PREFIX + name)}">{h(label[:60])}</option>')
            if options:
                addon += ('<template id="pluginAudioLanguageTemplate">'
                          f'<select class="audio-block-language" aria-label="{h(clip.label)} variant">'
                          f'{"".join(options)}</select></template>')
    selected = fields.get("audio", {}).get("value")
    audio = []
    for item in selected[:12] if isinstance(selected, list) else ():
        if not isinstance(item, str):
            continue
        payload = decode_tts_token(item)
        if item in allowed_audio or item in plugin_clips or decode_silence_token(item) or (payload and payload["engine"] != "google"):
            audio.append(item)
    color = value("color").removeprefix("#")
    color = color if re.fullmatch(r"[0-9a-fA-F]{6}", color) else ""
    picker_color = "#" + (color or "000000")
    enabled = " checked" if value("enabled") != "0" else ""
    switch_label = fields.get("enabled", {}).get("label")
    switch_label = h(switch_label if isinstance(switch_label, str) else "Send this broadcast")
    vendor = value("vendor_specific")
    vendor_editor = vendor_specific_editor_html(vendor, context={"mode": "message_custom", "plugin_id": package.key})
    return f"""
    <form method="post" class="plugin-message-editor">
        {csrf}
        <input type="hidden" name="plugin_digest" value="{h(package.digest)}">
        <input type="hidden" name="plugin_message_editor" value="1">
        <input type="hidden" name="plugin_vendor_existing" value="{h(vendor)}">
        <div class="form-group plugin-broadcast-toggle">
            <label class="main-label" for="dispatchEnabled">{switch_label}</label>
            <label class="switch"><input type="checkbox" id="dispatchEnabled" name="dispatch_enabled" role="switch"
                aria-label="{switch_label}" value="1" data-broadcast-enabled{enabled}><span class="slider"></span></label>
        </div>
        <div class="form-group">
            <label class="main-label" for="name">Name</label>
            <input type="text" name="name" id="name" class="form-control" maxlength="100" value="{h(value("title"))}">
        </div>
        <div id="audio-fields" class="form-group">
            <label class="main-label">Audio</label>
            {audio_transfer_html(allowed_audio, audio, offline_only=True, plugin_clips=plugin_clips, addon=addon)}
        </div>
        <div id="visual-fields">
            <div class="form-group">
                <label class="main-label" for="shortmessage">Short Message</label>
                <input type="text" name="shortmessage" id="shortmessage" class="form-control" maxlength="100" value="{h(value("short"))}">
            </div>
            <div class="form-group">
                <label class="main-label" for="longmessage">Long Message</label>
                {long_message_editor_html(value("long"), maxlength=4096)}
            </div>
            {message_icon_field_html(value("icon"))}
            {message_image_field_html(value("image"))}
            <div class="form-group">
                <label class="main-label" for="colorHex">Color</label>
                <div class="color-picker-container">
                    <input type="color" id="colorPicker" value="{picker_color}" class="color-picker-input" aria-label="Color picker">
                    <input type="text" name="color" id="colorHex" class="form-control" placeholder="000000" maxlength="6" value="{color}">
                </div>
            </div>
        </div>
        {select("expires", "expires_minutes", "Expiration")}
        {select("priority", "priority", "Priority")}
        {vendor_editor}
        <div class="form-actions"><button type="submit" class="btn-primary">{h(action.get("label", "Save Message"))}</button></div>
    </form>"""
