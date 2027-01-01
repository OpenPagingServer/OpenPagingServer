import xml.etree.ElementTree as ET

import endpoints
from srv.web.package_upload import package_upload_dialog


STYLE = """
#http-templates { margin-top:32px; }
#http-templates h2 { margin:0; font-weight:400; }
#http-templates .module-head { align-items:center; overflow-wrap:anywhere; }
#http-templates .module-head:last-child { border-bottom:0; }
#http-templates .module-controls { min-width:0; }
#http-template-wizard { width:min(640px, calc(100% - 40px)); }
.template-step, .template-rows { display:grid; gap:14px; }
#http-template-wizard [hidden] { display:none; }
.template-step h3 { margin:0; font-weight:500; }
.template-step label { display:grid; gap:5px; min-width:0; }
.template-step input:not([type=checkbox]), .template-step select, .template-step textarea {
    width:100%; box-sizing:border-box; padding:8px; border:1px solid var(--upload-border);
    border-radius:6px; background:var(--upload-input); color:inherit; font:inherit;
}
.template-step textarea { resize:vertical; }
.template-step button { justify-self:start; }
.template-row { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; align-items:end; }
.template-field-row { border:1px solid var(--upload-divider); border-radius:8px; padding:12px; }
@media(max-width:480px) { .template-row { grid-template-columns:minmax(0,1fr); } }
"""


SCRIPT = """
(() => {
    const wizard = document.getElementById('http-template-wizard');
    const form = wizard.querySelector('form');
    const steps = [...form.querySelectorAll('.template-step')];
    const back = form.querySelector('[data-template-back]');
    const next = form.querySelector('[data-template-next]');
    const save = form.querySelector('[type=submit]');
    let currentStep;
    function showStep(index, focus = true) {
        currentStep = index;
        steps.forEach((step, position) => { step.hidden = position !== index; });
        back.hidden = index === 0;
        next.hidden = index === steps.length - 1;
        save.hidden = !next.hidden;
        if (focus) steps[index].querySelector('h3').focus();
    }
    function validateStep() {
        for (const control of steps[currentStep].querySelectorAll('input, select, textarea')) {
            if (!control.reportValidity()) return false;
        }
        return true;
    }
    showStep(0, false);
    back.addEventListener('click', () => showStep(currentStep - 1));
    next.addEventListener('click', () => { if (validateStep()) showStep(currentStep + 1); });
    form.addEventListener('keydown', event => {
        if (currentStep === 0 && event.key === 'Enter' && event.target instanceof HTMLInputElement) {
            event.preventDefault();
            next.click();
        }
    });
    form.addEventListener('invalid', event => {
        const index = steps.indexOf(event.target.closest('.template-step'));
        if (index >= 0 && steps[index].hidden) showStep(index, false);
    }, true);
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (save.disabled) return;
        save.disabled = true;
        let error = form.querySelector('.package-upload-error');
        if (error) error.hidden = true;
        try {
            const response = await fetch(form.action, {
                method: 'POST',
                headers: { Accept: 'application/xml, application/json' },
                body: new FormData(form),
            });
            const contentType = response.headers.get('Content-Type') || '';
            if (contentType.startsWith('application/json')) {
                throw new Error((await response.json()).error || 'Unable to save the template.');
            }
            if (!response.ok || !contentType.startsWith('application/xml')) {
                throw new Error('Unable to save the template.');
            }
            const disposition = response.headers.get('Content-Disposition') || '';
            const filename = disposition.match(/filename="?([A-Za-z0-9_.-]+[.]xml)"?/i)?.[1];
            const objectUrl = URL.createObjectURL(await response.blob());
            const link = document.createElement('a');
            link.href = objectUrl;
            link.download = filename || 'http-template.xml';
            link.click();
            setTimeout(() => URL.revokeObjectURL(objectUrl), 30000);
            window.location.hash = 'http-templates';
            window.location.reload();
        } catch (failure) {
            if (!error) {
                error = document.createElement('p');
                error.className = 'package-upload-error';
                error.setAttribute('role', 'alert');
                form.querySelector('.package-upload-body').prepend(error);
            }
            error.textContent = failure.message;
            error.hidden = false;
            save.disabled = false;
        }
    });
    function updateOptions(row) {
        const options = row.querySelector('[name=field_options]');
        const isSelect = row.querySelector('[name=field_type]').value === 'select';
        options.parentElement.hidden = !isSelect;
        options.required = isSelect;
    }
    form.querySelectorAll('.template-field-row').forEach(updateOptions);
    form.addEventListener('change', event => {
        if (event.target.name === 'field_type') updateOptions(event.target.closest('.template-row'));
    });
    form.addEventListener('click', event => {
        const add = event.target.closest('[data-template-add]');
        if (add) {
            const rows = document.getElementById(add.dataset.templateAdd);
            rows.append(document.getElementById(rows.id + '-row').content.cloneNode(true));
            const row = rows.lastElementChild;
            if (row.classList.contains('template-field-row')) updateOptions(row);
            row.querySelector('input, select').focus();
        }
        const remove = event.target.closest('[data-template-remove]');
        if (remove) {
            const row = remove.closest('.template-row');
            const focusTarget = row.nextElementSibling?.querySelector('input, select') || row.parentElement.nextElementSibling;
            row.remove();
            focusTarget.focus();
        }
    });
    document.querySelectorAll('[data-template-delete]').forEach(form => {
        form.addEventListener('submit', event => {
            if (!window.confirm('Delete ' + form.dataset.templateDelete + '?')) event.preventDefault();
        });
    });
})();
"""


h = endpoints.h
FIELD_TYPES = ("text", "password", "number", "textarea", "select")
REQUEST_SETTINGS = {
    "auth_type": "Authentication type",
    "auth_username": "Username",
    "auth_password": "Password",
    "auth_header_name": "API key header name",
    "auth_header_value": "API key header value",
    "timeout": "Timeout (seconds)",
    "status_check": "Status check",
    "include_audio_only": "Include audio-only broadcasts",
    "audio_stop_url": "Audio stop URL",
    "multicast_codec": "Multicast codec",
    "multicast_range_start": "First multicast address",
    "multicast_range_end": "Last multicast address",
    "multicast_port_start": "First UDP port",
    "multicast_port_end": "Last UDP port",
    "multicast_start_delay_ms": "RTP start delay (ms)",
    "simultaneous_mode": "Simultaneous broadcast mode",
}


def form_rows(form, *names):
    return list(zip(*(form.getlist(name) for name in names), strict=True))


def wizard_values(form):
    return {
        "title": form.get("title", ""),
        "method": form.get("method", "POST"),
        "url": form.get("url", ""),
        "body": form.get("body", ""),
        "headers": form_rows(form, "header_name", "header_value"),
        "settings": form_rows(form, "setting_name", "setting_value"),
        "fields": form_rows(form, "field_name", "field_label", "field_type", "field_default", "field_required", "field_options"),
    }


def build_template(values):
    root = ET.Element("http-endpoint-template")
    ET.SubElement(root, "title").text = values["title"]
    fields = ET.SubElement(root, "fields")
    for name, label, kind, default, required, options in values["fields"]:
        field = ET.SubElement(fields, "field", name=name.strip(), label=label, type=kind, default=default, required=required)
        if kind == "select":
            for option in options.splitlines():
                value, _, option_label = option.partition("|")
                if option.strip():
                    ET.SubElement(field, "option", value=value.strip()).text = option_label.strip()
    request = ET.SubElement(root, "request")
    ET.SubElement(request, "method").text = endpoints.http_request_clean_method(values["method"])
    ET.SubElement(request, "url").text = values["url"]
    ET.SubElement(request, "body").text = values["body"]
    for name, value in values["headers"]:
        ET.SubElement(request, "header", name=name).text = value
    for name, value in values["settings"]:
        if name not in REQUEST_SETTINGS:
            raise ValueError("Choose a valid request setting.")
        ET.SubElement(request, name).text = value
    return ET.tostring(root, encoding="utf-8")


def options_html(options, selected):
    return "".join(
        f'<option value="{h(value)}"{" selected" if value == selected else ""}>{h(label)}</option>'
        for value, label in options
    )


def header_row(name="", value=""):
    return f"""<div class="template-row">
    <label>Header name<input name="header_name" value="{h(name)}" required></label>
    <label>Header value<input name="header_value" value="{h(value)}"></label>
    <button class="button subtle" type="button" data-template-remove>Remove Header</button>
</div>"""


def setting_row(name="", value=""):
    options = options_html(REQUEST_SETTINGS.items(), name)
    return f"""<div class="template-row">
    <label>Setting<select name="setting_name" required><option value="">Select</option>{options}</select></label>
    <label>Value<input name="setting_value" value="{h(value)}"></label>
    <button class="button subtle" type="button" data-template-remove>Remove Setting</button>
</div>"""


def field_row(name="", label="", kind="text", default="", required="false", choices=""):
    types = options_html(((kind, kind.title()) for kind in FIELD_TYPES), kind)
    required_options = options_html((("false", "No"), ("true", "Yes")), required)
    return f"""<div class="template-row template-field-row">
    <label>Field name<input name="field_name" value="{h(name)}" maxlength="64" required></label>
    <label>Label<input name="field_label" value="{h(label)}"></label>
    <label>Type<select name="field_type">{types}</select></label>
    <label>Default value<input name="field_default" value="{h(default)}" maxlength="{endpoints.HTTP_REQUEST_TEMPLATE_MAX_FIELD_LENGTH}"></label>
    <label>Required<select name="field_required">{required_options}</select></label>
    <label>Options (value | label)<textarea name="field_options" rows="3">{h(choices)}</textarea></label>
    <button class="button subtle" type="button" data-template-remove>Remove Field</button>
</div>"""


def render_wizard(csrf, values, error):
    methods = options_html(((method, method) for method in endpoints.HTTP_REQUEST_METHODS), values.get("method", "POST"))
    headers = "".join(header_row(*row) for row in values.get("headers", ()))
    settings = "".join(setting_row(*row) for row in values.get("settings", ()))
    fields = "".join(field_row(*row) for row in values.get("fields", ()))
    error_html = f'<p class="package-upload-error" role="alert">{h(error)}</p>' if error else ""
    return f"""<dialog id="http-template-wizard" class="package-upload" aria-labelledby="http-template-wizard-title">
    <header class="package-upload-header">
        <h2 id="http-template-wizard-title">Template Builder</h2>
        <button class="package-upload-close" type="button" data-package-upload-close aria-label="Close">
            <i class="fa-solid fa-xmark" aria-hidden="true"></i>
        </button>
    </header>
    <form method="post" enctype="multipart/form-data">
        <input type="hidden" name="action" value="build_http_template">
        {csrf}
        <div class="package-upload-body">
            {error_html}
            <div class="template-step">
                <h3 tabindex="-1">HTTP Request</h3>
                <label>Template name<input name="title" value="{h(values.get('title'))}" maxlength="255" required></label>
                <label>Method<select name="method">{methods}</select></label>
                <label>URL<input name="url" value="{h(values.get('url'))}" placeholder="https://${{field:host}}/page" required></label>
                <label>Body<textarea name="body" rows="4">{h(values.get('body'))}</textarea></label>
                <div class="template-rows" id="template-headers">{headers}</div>
                <button class="button subtle" type="button" data-template-add="template-headers">Add Header</button>
                <div class="template-rows" id="template-settings">{settings}</div>
                <button class="button subtle" type="button" data-template-add="template-settings">Add Setting</button>
            </div>
            <div class="template-step">
                <h3 tabindex="-1">Endpoint Fields</h3>
                <div class="template-rows" id="template-fields">{fields}</div>
                <button class="button subtle" type="button" data-template-add="template-fields">Add Field</button>
            </div>
        </div>
        <div class="package-upload-actions">
            <button class="package-upload-button subtle" type="button" data-package-upload-close>Cancel</button>
            <button class="package-upload-button subtle" type="button" data-template-back hidden>Back</button>
            <button class="package-upload-button" type="button" data-template-next hidden>Next</button>
            <button class="package-upload-button" type="submit">Save Template</button>
        </div>
    </form>
    <template id="template-headers-row">{header_row()}</template>
    <template id="template-settings-row">{setting_row()}</template>
    <template id="template-fields-row">{field_row()}</template>
</dialog>"""


def render_section(templates, token, *, values, wizard_error, upload_error, delete_error, notice):
    csrf = f'<input type="hidden" name="template_csrf" value="{h(token)}">'
    notice_html = f'<div class="success" role="status">{h(notice)}</div>' if notice else ""
    if delete_error:
        notice_html += f'<div class="error" role="alert">{h(delete_error)}</div>'
    rows = "".join(
        f"""<div class="module-head">
    <div class="module-title">{h(template['title'])}</div>
    <form method="post" action="#http-templates" class="module-controls" data-template-delete="{h(template['title'])}">
        {csrf}
        <input type="hidden" name="action" value="delete_http_template">
        <input type="hidden" name="template_id" value="{h(template['id'])}">
        <button class="toggle-button enabled" type="submit">Delete</button>
    </form>
</div>"""
        for template in templates
    ) or '<div class="muted">No HTTP templates.</div>'
    upload_dialog = package_upload_dialog(
        "http-template-upload", "Upload Template", "Choose an XML template",
        ".xml", endpoints.HTTP_REQUEST_TEMPLATE_UPLOAD_LIMIT, "template_xml",
        f'{csrf}<input type="hidden" name="action" value="upload_http_template">',
        error=upload_error, max_bytes=endpoints.HTTP_REQUEST_TEMPLATE_MAX_XML_BYTES,
    )
    return f"""<section id="http-templates" aria-labelledby="http-templates-title">
    <div class="header-actions">
        <h2 id="http-templates-title">HTTP Templates</h2>
        <div class="toolbar">
            <button class="package-upload-button" type="button" data-package-upload-open="http-template-upload">
                <i class="fa-solid fa-upload" aria-hidden="true"></i> Upload Template
            </button>
            <button class="package-upload-button" type="button" data-package-upload-open="http-template-wizard">
                <i class="fa-solid fa-hammer" aria-hidden="true"></i> Template Builder
            </button>
        </div>
    </div>
    {notice_html}
    <div class="module-card">{rows}</div>
    {upload_dialog}
    {render_wizard(csrf, values, wizard_error)}
</section>"""
