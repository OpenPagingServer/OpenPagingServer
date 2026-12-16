"""Management form for ordered transparent trunk routing rules."""

import json
import re

import endpoints
from sip.transparent import LABEL, PROFILE_TABLE, decode_rules, dial_string, normalize_call_number_variables
from srv.web.app import audio_files, call_recording_available, h, settings, truthy, user_can_access_asset
from srv.web.font_support import normalize_message_font
from srv.web.pages.messages.form_common import (
    MESSAGE_FORM_SCRIPT, MESSAGE_FORM_STYLE, _audio_block_item_html,
    audio_transfer_html, message_font_field_html, message_icon_field_html,
    message_image_field_html, message_variable_field_html, message_variable_guide_html,
    resolve_message_icon_value, resolve_message_image_value,
    vendor_specific_editor_html, vendor_specific_from_form,
)
from tts import available_tts_voices, decode_silence_token, decode_tts_token, encode_tts_token


TRANSPARENT_STYLE = """
#transparentForm { min-width:0; }
#transparentForm .form-surface { width:100%; box-sizing:border-box; }
.transparent-rules { --rule-border:#e6e8eb; --rule-heading:#f5f6f7; min-width:0; }
.transparent-rule-toolbar { display:flex; justify-content:space-between; align-items:center; gap:12px; margin-bottom:10px; }
.transparent-rule-toolbar h2 { margin:0; font-size:1.1em; font-weight:500; }
#transparentForm button[type="submit"], #addTransparentRule { background:var(--ops-accent); color:#fff; }
.transparent-rule-table { border:1px solid var(--rule-border); border-radius:8px; }
.transparent-rule {
    display:grid; grid-template-columns:minmax(78px,1fr) minmax(85px,1fr) minmax(80px,1fr)
    minmax(100px,1fr) minmax(114px,1.35fr) 76px minmax(98px,1.15fr) minmax(92px,1.2fr) minmax(86px,1fr) 116px;
    gap:8px; align-items:start; padding:10px;
}
.transparent-rule-head {
    align-items:center; background:var(--rule-heading); border-radius:8px 8px 0 0;
    font-size:.82em; font-weight:600;
}
.transparent-rule-table .transparent-rule:not(.transparent-rule-head) { border-top:1px solid var(--rule-border); }
.transparent-cell { display:grid; gap:5px; min-width:0; }
.transparent-cell-label { display:none; }
.transparent-cell .control, .transparent-cell .dropdown-checklist summary, .transparent-message-button {
    width:100%; min-width:0; min-height:38px; padding:8px; box-sizing:border-box; font-size:.88em;
}
.transparent-cell .dropdown-checklist summary, .transparent-message-button {
    display:flex; align-items:center; gap:6px; white-space:nowrap;
}
.transparent-cell .dropdown-checklist summary { justify-content:space-between; }
.transparent-cell .dropdown-checklist .dropdown-panel { min-width:160px; }
.transparent-cell .dropdown-checklist summary span, [data-message-label] { overflow:hidden; text-overflow:ellipsis; }
.transparent-message-button { text-align:left; border:1px solid var(--rule-border); }
#transparentForm .transparent-message-button, #transparentForm .transparent-actions button {
    color:inherit; background:transparent;
}
#transparentForm .transparent-message-button:hover, #transparentForm .transparent-actions button:hover { background:var(--rule-heading); }
.transparent-actions { display:flex; align-items:center; min-height:38px; }
.transparent-actions button { display:grid; place-items:center; width:28px; height:32px; padding:0; font-size:1.1em; }
#addTransparentRule { display:grid; place-items:center; width:38px; height:38px; padding:0; font-size:1.45em; }
.transparent-recording .md-checkbox-container { min-height:38px; }
.transparent-icon > i, #transparentForm.icons-ready .transparent-icon-fallback { display:none; }
#transparentForm.icons-ready .transparent-icon > i { display:inline-block; }
#transparentForm input[name=direct_media]:focus-visible + .md-checkmark,
.transparent-recording input:focus-visible + .md-checkmark { outline:2px solid var(--ops-accent); outline-offset:2px; }
.transparent-recording input:disabled + .md-checkmark { opacity:.5; cursor:not-allowed; }
#transparentMessageDialog {
    color-scheme:light; color:#202124; background:#fff; width:min(680px, calc(100vw - 32px));
    max-height:none; box-sizing:border-box; padding:0; border:1px solid #e6e8eb;
    border-radius:14px; box-shadow:0 18px 50px #0004; overflow:visible;
}
#transparentMessageDialog::backdrop { background:#0007; }
.transparent-dialog-form { display:flex; flex-direction:column; max-height:min(85vh, 780px); }
.transparent-dialog-header, .transparent-dialog-actions { padding:14px 20px; }
.transparent-dialog-header { display:flex; justify-content:space-between; align-items:center; gap:12px; border-bottom:1px solid #8883; }
.transparent-dialog-header h2 { font-size:1.2em; font-weight:500; margin:0; }
.transparent-dialog-body { overflow:auto; padding:16px 20px; }
.transparent-dialog-body > .row, #transparentTemplateFields { margin-bottom:16px; }
.transparent-dialog-actions { display:flex; justify-content:flex-end; gap:8px; border-top:1px solid #8883; }
#transparentMessageDialog .transparent-dialog-secondary { color:inherit; background:transparent; }
#transparentMessageError { color:#b71c1c; margin:0 20px 12px; }
#transparentMessageDialog .color-picker-input { width:44px; flex:0 0 44px; padding:2px; }
#transparentMessageDialog #colorHex { max-width:150px; }
@media(max-width:1120px) {
    .transparent-rule-head { display:none; }
    .transparent-rule { grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; padding:14px; }
    .transparent-rule-table .transparent-rule:first-child { border-top:0; }
    .transparent-cell-label { display:block; font-size:.85em; font-weight:500; }
    .transparent-actions { align-self:end; justify-content:flex-end; grid-column:span 2; }
}
@media(max-width:620px) {
    .transparent-rule { grid-template-columns:repeat(2,minmax(0,1fr)); }
    .transparent-actions { grid-column:auto; }
}
@media(max-width:350px) {
    .transparent-rule { grid-template-columns:minmax(0,1fr); }
}
@media(prefers-color-scheme:dark) {
    .transparent-rules { --rule-border:#3a3a3a; --rule-heading:#303030; }
    #transparentMessageDialog { color-scheme:dark; background:#232323; border-color:#3a3a3a; color:#e0e0e0; }
    #transparentMessageError { color:#ff9e9e; }
}
"""


def rule_icon(name, fallback):
    return (
        f'<span class="transparent-icon" aria-hidden="true"><i class="fa-solid fa-{name}"></i>'
        f'<span class="transparent-icon-fallback">{fallback}</span></span>'
    )


def normalize_custom_number_variables(message):
    for key in ("name", "shortmessage", "longmessage"):
        message[key] = normalize_call_number_variables(message.get(key))
    if isinstance(message.get("audio"), list):
        for index, entry in enumerate(message["audio"]):
            if isinstance(entry, str) and (tts := decode_tts_token(entry)):
                updated = normalize_call_number_variables(tts["text"])
                if updated != tts["text"]:
                    tts["text"] = updated
                    message["audio"][index] = encode_tts_token(tts)
    return message


def clean_custom_message(values, available_audio):
    if not isinstance(values, dict):
        raise ValueError("Enter a custom broadcast message.")
    message = {key: str(values.get(key) or "").strip() for key in ("name", "shortmessage", "longmessage")}
    message["audio"] = values.get("audio") or []
    if not isinstance(message["audio"], list) or any(
        not isinstance(item, str) or not (item in available_audio or decode_silence_token(item) or decode_tts_token(item))
        for item in message["audio"]
    ):
        raise ValueError("Select audio from Assets or add it using the audio editor.")
    message["icon"] = resolve_message_icon_value(values.get("icon"))
    message["image"] = resolve_message_image_value(values.get("image"))
    if not any(message[key] for key in ("shortmessage", "longmessage", "audio", "image")):
        raise ValueError("Enter a message or add audio or an image.")
    color = str(values.get("color") or "").removeprefix("#").upper()
    message["color"] = color if re.fullmatch(r"[0-9A-F]{6}", color) else "C62828"
    message["font"] = normalize_message_font(values.get("font"))
    priority = values.get("priority")
    message["priority"] = priority if priority in ("Low", "Normal", "High", "Emergency") else "Normal"
    vendor_fields = values.get("vendor_fields")
    message["vendor_fields"] = {
        key: str(value) for key, value in vendor_fields.items() if key.startswith("vendor_specific__")
    } if isinstance(vendor_fields, dict) else {}
    message["vendor_specific"] = vendor_specific_from_form(message["vendor_fields"])
    return normalize_custom_number_variables(message)


def render_profile(request, page, user, profile_id=None, action="edit"):
    profile = {}
    if profile_id:
        rows = endpoints.sip_query_all(f"SELECT * FROM `{PROFILE_TABLE}` WHERE id=%s", (profile_id,))
        if not rows:
            return page(LABEL, "<p>Profile not found.</p>", "endpoints", user, status=404)
        profile = rows[0]
    if action == "delete":
        if request.method == "POST":
            endpoints.sip_execute(f"DELETE FROM `{PROFILE_TABLE}` WHERE id=%s", (profile_id,))
            return endpoints.sip_endpoint_saved(request, page, user)
        return page(LABEL, f'<form method="post"><p>Delete {h(profile["name"])}?</p><button>Delete</button></form>', "endpoints", user)

    trunks = endpoints.sip_trunk_output_choices()
    groups = endpoints.sip_fetch_groups()
    messages = endpoints.sip_fetch_messages()
    trunk_ids = {str(row["id"]) for row in trunks}
    group_ids = {str(row["id"]) for row in groups}
    message_ids = {str(row["id"]) for row in messages}
    available_audio = [name for name in audio_files() if user_can_access_asset(user, name)]
    recording_enabled = call_recording_available()
    rules = decode_rules(profile.get("rules"))
    legacy_record_calls = bool(profile.get("record_calls"))
    for rule in rules:
        rule.setdefault("record_calls", legacy_record_calls)
        if isinstance(rule.get("custom_message"), dict):
            normalize_custom_number_variables(rule["custom_message"])
    error = ""
    if request.method == "POST":
        form = request.form
        profile.update(
            name=form.get("name", "").strip(), inbound_trunk=form.get("inbound_trunk"),
            direct_media=bool(form.get("direct_media")),
        )
        rules = decode_rules(form.get("rules"))
        try:
            if not profile["name"] or len(profile["name"]) > 255 or profile["inbound_trunk"] not in trunk_ids:
                raise ValueError("Enter a profile name and select an inbound trunk.")
            if endpoints.sip_query_all(
                f"SELECT id FROM `{PROFILE_TABLE}` WHERE inbound_trunk=%s AND name=%s AND id<>%s LIMIT 1",
                (profile["inbound_trunk"], profile["name"], profile_id or 0),
            ):
                raise ValueError("A profile with that name already exists for this inbound trunk.")
            if not rules:
                raise ValueError("Add at least one routing rule.")
            for rule in rules:
                rule["record_calls"] = rule.get("record_calls", legacy_record_calls) is True
                for key in ("match", "target", "translation", "caller_id_override"):
                    value = str(rule.get(key) or "").strip()
                    if value and not dial_string(value):
                        raise ValueError("Use digits, +, * or # in number fields.")
                    rule[key] = value
                if rule.get("outbound_trunk") not in trunk_ids - {profile["inbound_trunk"]}:
                    raise ValueError("Select a different outbound trunk for each rule.")
                if rule.get("target_type") not in {"exact", "prefix"}:
                    raise ValueError("Select an exact or prefix match.")
                if rule.get("custom_message") is not None:
                    rule["custom_message"] = clean_custom_message(rule["custom_message"], available_audio)
                    rule["message"] = ""
                if rule.get("custom_message") or rule.get("message"):
                    recipients = rule.get("recipients")
                    if (rule.get("message") and rule["message"] not in message_ids) or not isinstance(recipients, list) or not recipients or any(
                        str(recipient) not in group_ids for recipient in recipients
                    ):
                        raise ValueError("Select a message and recipients for each broadcast rule.")
            values = (profile["name"], profile["inbound_trunk"], profile["direct_media"], False, json.dumps(rules))
            if profile_id:
                endpoints.sip_execute(
                    f"UPDATE `{PROFILE_TABLE}` SET name=%s, inbound_trunk=%s, direct_media=%s, record_calls=%s, rules=%s WHERE id=%s",
                    (*values, profile_id),
                )
            else:
                endpoints.sip_execute(
                    f"INSERT INTO `{PROFILE_TABLE}` (name, inbound_trunk, direct_media, record_calls, rules) VALUES (%s,%s,%s,%s,%s)",
                    values,
                )
            return endpoints.sip_endpoint_saved(request, page, user)
        except (ValueError, RuntimeError) as exc:
            error = f'<p class="error" role="alert">{h(exc)}</p>'

    trunk_options = "".join(
        f'<option value="{h(row["id"])}"{ " selected" if str(row["id"]) == str(profile.get("inbound_trunk")) else ""}>'
        f'{h(endpoints.siptrunks_row_name(row))}</option>' for row in trunks
    )
    message_options = "".join(f'<option value="{h(row["id"])}">{h(row["name"])}</option>' for row in messages)
    recipient_options = "".join(
        f'<label class="md-checkbox-container"><input type="checkbox" value="{h(row["id"])}">'
        f'<span class="md-checkmark"></span><span class="md-checkbox-text">{h(row["name"])}</span></label>'
        for row in groups
    ) or '<span class="hint">No groups configured.</span>'
    direct_checked = " checked" if profile.get("direct_media") else ""
    record_disabled = "" if recording_enabled else " disabled"
    title_field = message_variable_field_html(
        "transparentTitle", "Title",
        '<input id="transparentTitle" name="name" class="form-control" maxlength="255">',
    )
    short_field = message_variable_field_html(
        "shortmessage", "Short Message", '<input id="shortmessage" name="shortmessage" class="form-control">',
    )
    long_field = message_variable_field_html(
        "longmessage", "Long Message", '<textarea id="longmessage" name="longmessage" class="form-control textarea-long" rows="5"></textarea>',
    )
    call_variables = "".join(
        f"""<button type="button" class="message-variable-choice" onclick="insertVariableWithOption('{key}', '')">{label}</button>"""
        for key, label in (("originnum", "Origin number"), ("targetnum", "Target number"), ("translatednum", "Translated number"))
    )
    voices = available_tts_voices()
    saved_audio = {}
    for rule in rules:
        custom = rule.get("custom_message")
        if isinstance(custom, dict) and isinstance(custom.get("audio"), list):
            for entry in custom["audio"]:
                if isinstance(entry, str):
                    saved_audio[entry] = _audio_block_item_html(entry, voices)
    body = f"""
    <style>
    @scope (#transparentMessageDialog) {{ {MESSAGE_FORM_STYLE} }}
    {TRANSPARENT_STYLE}
    </style>
    {error}
    <form method="post" class="grid" id="transparentForm">
      <div class="grid form-surface">
        <div class="row"><label for="profileName">Name</label><input id="profileName" class="control" name="name" value="{h(profile.get('name') or '')}" maxlength="255" required></div>
        <div class="row"><label for="profileInbound">Inbound trunk</label><select id="profileInbound" class="control" name="inbound_trunk" required><option value="">Select a trunk</option>{trunk_options}</select></div>
        <label class="md-checkbox-container"><input name="direct_media" type="checkbox"{direct_checked}><span class="md-checkmark" aria-hidden="true"></span><span class="md-checkbox-text">Allow Direct Media</span></label>
      </div>
      <section class="transparent-rules" aria-labelledby="transparentRulesTitle">
        <div class="transparent-rule-toolbar">
          <h2 id="transparentRulesTitle">Routing rules</h2>
          <button type="button" id="addTransparentRule" aria-label="Add rule" title="Add rule">{rule_icon("plus", "+")}</button>
        </div>
        <div class="transparent-rule-table">
          <div class="transparent-rule transparent-rule-head" aria-hidden="true">
          <span>Match</span><span>Target NUM</span><span>Translation</span><span>Caller ID override</span><span>Outbound trunk</span><span>Call recording</span>
          <span>Recipients</span><span>Send message</span><span>Note</span><span>Actions</span>
          </div>
          <div id="transparentRuleRows"></div>
        </div>
      </section>
      <input type="hidden" name="rules" value="{h(json.dumps(rules))}">
      <button type="submit">Save</button>
    </form>
    <template id="transparentRuleTemplate">
      <div class="transparent-rule">
        <div class="transparent-cell"><span class="transparent-cell-label" aria-hidden="true">Match</span><input class="control" data-field="match" aria-label="Match source number" placeholder="Any" inputmode="tel"></div>
        <div class="transparent-cell"><span class="transparent-cell-label" aria-hidden="true">Target NUM</span><input class="control" data-field="target" aria-label="Target NUM" placeholder="Any" inputmode="tel">
          <select class="control" data-field="target_type" aria-label="Target match type"><option value="exact">Exact</option><option value="prefix">Prefix</option></select></div>
        <div class="transparent-cell"><span class="transparent-cell-label" aria-hidden="true">Translation</span><input class="control" data-field="translation" aria-label="Translation" inputmode="tel"></div>
        <div class="transparent-cell"><span class="transparent-cell-label" aria-hidden="true">Caller ID override</span><input class="control" data-field="caller_id_override" aria-label="Caller ID override" placeholder="Original" inputmode="tel" maxlength="100"></div>
        <div class="transparent-cell"><span class="transparent-cell-label" aria-hidden="true">Outbound trunk</span><select class="control" data-field="outbound_trunk" aria-label="Outbound trunk" required><option value="">Select a trunk</option>{trunk_options}</select></div>
        <div class="transparent-cell transparent-recording">
          <span class="transparent-cell-label" aria-hidden="true">Call recording</span>
          <label class="md-checkbox-container"><input type="checkbox" data-field="record_calls" aria-label="Record call"{record_disabled}><span class="md-checkmark" aria-hidden="true"></span></label>
        </div>
        <div class="transparent-cell">
          <span class="transparent-cell-label" aria-hidden="true">Recipients</span>
          <details class="dropdown-checklist"><summary aria-label="Recipients"><span>Select groups</span>{rule_icon("chevron-down", "▾")}</summary><div class="dropdown-panel">{recipient_options}</div></details>
        </div>
        <div class="transparent-cell">
          <span class="transparent-cell-label" aria-hidden="true">Send message</span>
          <input type="hidden" data-field="message">
          <button type="button" class="transparent-message-button" data-action="message" title="Edit message">{rule_icon("pen", "✎")} <span data-message-label>None</span></button>
        </div>
        <div class="transparent-cell"><span class="transparent-cell-label" aria-hidden="true">Note</span><input class="control" data-field="note" aria-label="Note" maxlength="255" placeholder="Optional note"></div>
        <div class="transparent-actions">
          <button data-action="up" type="button" title="Move up" aria-label="Move up">{rule_icon("chevron-up", "↑")}</button>
          <button data-action="down" type="button" title="Move down" aria-label="Move down">{rule_icon("chevron-down", "↓")}</button>
          <button data-action="copy" type="button" title="Duplicate row" aria-label="Duplicate row">{rule_icon("copy", "⧉")}</button>
          <button data-action="remove" type="button" title="Delete row" aria-label="Delete row">{rule_icon("trash", "×")}</button>
        </div>
      </div>
    </template>
    <dialog id="transparentMessageDialog" aria-labelledby="transparentMessageTitle">
      <form method="dialog" class="transparent-dialog-form">
        <header class="transparent-dialog-header">
          <h2 id="transparentMessageTitle">Edit Message</h2>
          <button type="button" class="transparent-dialog-secondary" id="closeTransparentMessage" aria-label="Close">×</button>
        </header>
        <div class="transparent-dialog-body">
        <div class="row">
        <label for="transparentMessageMode">Send message</label>
        <select id="transparentMessageMode" class="form-control">
          <option value="custom">Custom message</option><option value="none">Do not send a message</option>
          <option value="template">Use a saved message</option>
        </select>
        </div>
        <div id="transparentTemplateFields" hidden>
          <label for="transparentMessage">Saved message</label>
          <select id="transparentMessage" class="form-control"><option value="">Select a message</option>{message_options}</select>
        </div>
        <div id="transparentCustomFields">
          {title_field}{short_field}{long_field}
          <div class="form-group"><label class="main-label">Audio</label>{audio_transfer_html(available_audio)}</div>
          {message_icon_field_html()}{message_image_field_html()}{message_font_field_html()}
          <div class="form-group">
            <label class="main-label" for="colorPicker">Color</label>
            <div class="color-picker-container">
              <input type="color" id="colorPicker" class="color-picker-input" value="#C62828">
              <input type="text" name="color" id="colorHex" class="form-control" aria-label="Hex color" maxlength="6" value="C62828">
            </div>
          </div>
          <div class="form-group">
            <label class="main-label" for="priority">Priority</label>
            <select id="priority" name="priority" class="form-control">
              <option>Low</option><option selected>Normal</option><option>High</option><option>Emergency</option>
            </select>
          </div>
          {vendor_specific_editor_html(context={"mode": "message_custom"})}
          {message_variable_guide_html(call_variables)}
        </div>
        </div>
        <p role="alert" id="transparentMessageError" hidden></p>
        <footer class="transparent-dialog-actions">
          <button type="button" class="transparent-dialog-secondary" id="cancelTransparentMessage">Cancel</button>
          <button type="button" class="btn-primary" id="saveTransparentMessage">Save Message</button>
        </footer>
      </form>
    </dialog>
    <input type="hidden" id="transparentSavedAudio" value="{h(json.dumps(saved_audio))}">
    <script>{MESSAGE_FORM_SCRIPT}</script>
    """
    script = r"""
    <script>
    (() => {
      const form = document.getElementById('transparentForm');
      document.fonts?.load('900 16px "Font Awesome 6 Free"', '\uf0c5').then(fonts => {
        if (fonts.length) form.classList.add('icons-ready');
      }).catch(() => {});
      const rows = document.getElementById('transparentRuleRows');
      const template = document.getElementById('transparentRuleTemplate');
      const dialog = document.getElementById('transparentMessageDialog');
      const message = document.getElementById('transparentMessage');
      const mode = document.getElementById('transparentMessageMode');
      const customFields = document.getElementById('transparentCustomFields');
      const templateFields = document.getElementById('transparentTemplateFields');
      const error = document.getElementById('transparentMessageError');
      const customMessages = new WeakMap();
      const audioMarkup = new Map(Object.entries(JSON.parse(document.getElementById('transparentSavedAudio').value)));
      const messageFields = Array.from(customFields.querySelectorAll('[name]')).filter(field =>
        ['name', 'shortmessage', 'longmessage', 'color', 'font', 'priority'].includes(field.name)
      );
      const vendorFields = Array.from(customFields.querySelectorAll('[name^="vendor_specific__"]'));
      let editingRow = null;
      function updateRecipients(row) {
        const selected = Array.from(row.querySelectorAll('details input:checked'));
        const summary = row.querySelector('details summary span');
        summary.textContent = selected.length === 1
          ? selected[0].closest('label').querySelector('.md-checkbox-text').textContent
          : selected.length ? selected.length + ' selected' : 'Select groups';
      }
      function updateMessageLabel(row) {
        const id = row.querySelector('[data-field="message"]').value;
        const option = Array.from(message.options).find(option => option.value === id);
        const custom = customMessages.get(row);
        row.querySelector('[data-message-label]').textContent = custom
          ? custom.name || 'Custom message'
          : id ? option?.textContent || 'Unavailable' : 'None';
      }
      function read(row) {
        const values = Object.fromEntries(Array.from(row.querySelectorAll('[data-field]'), field => [
          field.dataset.field, field.type === 'checkbox' ? field.checked : field.value
        ]));
        values.recipients = Array.from(row.querySelectorAll('details input:checked'), input => input.value);
        if (customMessages.has(row)) values.custom_message = customMessages.get(row);
        return values;
      }
      function add(values = {}, after = null) {
        const row = template.content.firstElementChild.cloneNode(true);
        row.querySelectorAll('[data-field]').forEach(field => {
          if (field.type === 'checkbox') field.checked = values[field.dataset.field] === true;
          else field.value = values[field.dataset.field] || (field.dataset.field === 'target_type' ? 'exact' : '');
        });
        row.querySelectorAll('details input').forEach(input => {
          input.checked = (values.recipients || []).includes(input.value);
        });
        if (values.custom_message) customMessages.set(row, values.custom_message);
        updateMessageLabel(row);
        updateRecipients(row);
        if (after) after.after(row);
        else rows.append(row);
      }
      const saved = JSON.parse(form.elements.rules.value);
      (saved.length ? saved : [{}]).forEach(rule => add(rule));
      function updateMode() {
        customFields.hidden = mode.value !== 'custom';
        templateFields.hidden = mode.value !== 'template';
        error.hidden = true;
      }
      mode.addEventListener('change', updateMode);
      function loadCustom(custom) {
        messageFields.forEach(field => {
          field.value = custom[field.name] || ({color: 'C62828', priority: 'Normal'})[field.name] || '';
        });
        const hex = document.getElementById('colorHex').value;
        document.getElementById('colorPicker').value = /^[da-f]{6}$/i.test(hex) ? '#' + hex : '#C62828';
        const icon = Array.from(customFields.querySelectorAll('#messageIconPickerModal [data-name]')).find(button => button.dataset.name === custom.icon);
        clearMessageIconSelection();
        if (icon) chooseMessageIconAsset(icon);
        else if (custom.icon) setMessageIconSelection(custom.icon, '', false, 'empty', '');
        const image = Array.from(customFields.querySelectorAll('#messageImagePickerModal [data-name]')).find(button => button.dataset.name === custom.image);
        setMessageImageSelection(custom.image || '', image?.dataset.url || '');
        vendorFields.forEach(field => {
          const value = custom.vendor_fields?.[field.name] || '';
          if (field.type === 'checkbox' || field.type === 'radio') field.checked = value === field.value;
          else field.value = value;
        });
        customFields.querySelectorAll('.audio-block-item').forEach(item => item.remove());
        for (const entry of Array.isArray(custom.audio) ? custom.audio : []) {
          const template = document.createElement('template');
          template.innerHTML = audioMarkup.get(entry) || '';
          if (template.content.firstElementChild) appendAudioBlockItem(template.content.firstElementChild);
        }
        updateAudioBlockEmptyState();
      }
      document.getElementById('addTransparentRule').addEventListener('click', () => add());
      rows.addEventListener('change', event => {
        if (event.target.matches('details input')) updateRecipients(event.target.closest('.transparent-rule'));
      });
      rows.addEventListener('toggle', event => {
        if (!event.target.matches('details[open]')) return;
        rows.querySelectorAll('details[open]').forEach(menu => {
          if (menu !== event.target) menu.open = false;
        });
      }, true);
      rows.addEventListener('keydown', event => {
        const menu = event.target.closest('details[open]');
        if (event.key === 'Escape' && menu) {
          menu.open = false;
          menu.querySelector('summary').focus();
        }
      });
      document.addEventListener('click', event => {
        rows.querySelectorAll('details[open]').forEach(menu => {
          if (!menu.contains(event.target)) menu.open = false;
        });
      });
      rows.addEventListener('click', event => {
        const button = event.target.closest('[data-action]');
        if (!button) return;
        const row = button.closest('.transparent-rule');
        if (button.dataset.action === 'up' && row.previousElementSibling) row.previousElementSibling.before(row);
        if (button.dataset.action === 'down' && row.nextElementSibling) row.nextElementSibling.after(row);
        if (button.dataset.action === 'copy') add(read(row), row);
        if (button.dataset.action === 'remove') row.remove();
        if (button.dataset.action === 'message') {
          editingRow = row;
          message.value = row.querySelector('[data-field="message"]').value;
          const custom = customMessages.get(row);
          mode.value = !custom && message.value ? 'template' : 'custom';
          loadCustom(custom || {});
          updateMode();
          dialog.showModal();
        }
      });
      document.getElementById('closeTransparentMessage').addEventListener('click', () => dialog.close());
      document.getElementById('cancelTransparentMessage').addEventListener('click', () => dialog.close());
      dialog.addEventListener('keydown', event => {
        if (event.key === 'Escape' && dialog.querySelector('.message-variable-modal.open, .message-icon-picker-modal.open, .audio-block-modal.open')) {
          event.preventDefault();
        }
      });
      document.getElementById('saveTransparentMessage').addEventListener('click', () => {
        if (!editingRow) return;
        if (mode.value === 'template' && !message.value) {
          error.textContent = 'Select a saved message.';
          error.hidden = false;
          return;
        }
        if (mode.value === 'custom') {
          const custom = Object.fromEntries(messageFields.map(field => [field.name, field.value]));
          custom.icon = messageIconElements().input.value;
          custom.image = document.getElementById('messageImageValue').value;
          custom.vendor_fields = Object.fromEntries(vendorFields.filter(field =>
            !['checkbox', 'radio'].includes(field.type) || field.checked
          ).map(field => [field.name, field.value]));
          custom.audio = Array.from(customFields.querySelectorAll('.audio-block-item'), item => {
            const value = item.querySelector('input[name="audio_files[]"]').value;
            audioMarkup.set(value, item.outerHTML);
            return value;
          });
          if (!custom.shortmessage.trim() && !custom.longmessage.trim() && !custom.image && !custom.audio.length) {
            error.textContent = 'Enter a message or add audio or an image.';
            error.hidden = false;
            return;
          }
          customMessages.set(editingRow, custom);
        } else {
          customMessages.delete(editingRow);
        }
        editingRow.querySelector('[data-field="message"]').value = mode.value === 'template' ? message.value : '';
        updateMessageLabel(editingRow);
        dialog.close();
      });
      dialog.addEventListener('close', () => { editingRow = null; });
      form.addEventListener('submit', () => {
        form.elements.rules.value = JSON.stringify(Array.from(rows.children, read));
      });
    })();
    </script>
    """
    return page(LABEL, endpoints.sip_form_frame(body + script), "endpoints", user)
