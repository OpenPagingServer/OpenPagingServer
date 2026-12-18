from srv.web.app import *
import html
import io
import json
import os
import re
from contextlib import redirect_stdout
from pathlib import Path

from srv.web.package_upload import PACKAGE_UPLOAD_SCRIPT, PACKAGE_UPLOAD_STYLE, package_upload_dialog


def h(value):
    return html.escape("" if value is None else str(value), quote=True)


BR_TAG_RE = re.compile(r"&lt;br\s*/?&gt;", re.IGNORECASE)


def render_description_html(value):
    escaped = h(value).replace("\r\n", "\n").replace("\r", "\n")
    escaped = BR_TAG_RE.sub("<br>", escaped)
    return escaped.replace("\n", "<br>")


def frame_safe_name(value):
    return re.fullmatch(r"[A-Za-z0-9_-]+", str(value or "")) is not None


def frame_response(title, body, active="endpoints", user=None, status=200):
    return Response(
        f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{h(title)}</title><link rel="stylesheet" href="/assets/theme.css"><link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css"></head>
<body>{body}<script>
(function() {{
  function sendHeight() {{
    var html = document.documentElement;
    if (html && html.style.overflow === 'hidden') return;
    var body = document.body;
    var height = body ? Math.max(body.scrollHeight, body.offsetHeight) : (html ? html.offsetHeight : 0);
    if (window.parent && window.parent !== window) {{
      window.parent.postMessage({{ type: 'ops-frame-height', height: height }}, window.location.origin);
    }}
  }}
  window.addEventListener('load', sendHeight);
  window.addEventListener('resize', sendHeight);
  if (window.ResizeObserver) {{
    const observer = new ResizeObserver(sendHeight);
    observer.observe(document.documentElement);
    if (document.body) observer.observe(document.body);
  }} else {{
    setInterval(sendHeight, 300);
  }}
  setTimeout(sendHeight, 0);
}})();
</script></body>
</html>""",
        status=status,
        mimetype="text/html",
    )


def chooser_response(module, forms, *, upload_error=""):
    if module == "siptrunks" and "transparent" in forms:
        product_name = settings().get("product_name") or "Open Paging Server"
        forms = dict(forms)
        forms["transparent"] = dict(forms["transparent"], description=forms["transparent"]["description"].replace("{productname}", product_name))
    style = "body{font-family:var(--ops-ui-font, Tahoma,sans-serif);margin:0;padding:18px;color:#202124;background:#fff}.title{font-size:1.25em;font-weight:500;margin:0 0 14px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}.card{display:flex;flex-direction:column;gap:8px;min-height:112px;padding:16px;border:1px solid #ddd;border-radius:8px;text-decoration:none;color:inherit;background:#fff;box-shadow:0 2px 4px rgba(0,0,0,.08)}.card:hover,.card:focus{border-color:var(--ops-accent);box-shadow:0 0 0 2px rgba(200,101,76,.15);outline:none}.name{font-weight:500}.desc{color:#555;line-height:1.4;font-size:.95em}@media(prefers-color-scheme:dark){body{background:#1e1e1e;color:#e0e0e0}.card{background:#171717;border-color:#333}.card:hover,.card:focus{border-color:var(--ops-accent);box-shadow:0 0 0 2px rgba(200,101,76,.18)}.desc{color:#bbb}}"
    style += """
.chooser-header:has(button){display:flex;justify-content:space-between;align-items:center;gap:12px;min-height:40px;margin-bottom:8px}
.chooser-header:has(button) .title{margin:0}
.card[hidden]{display:none}
.advanced-trigger{
  display:grid;place-items:center;flex:none;width:40px;height:40px;padding:0;
  border:0;border-radius:50%;background:transparent;color:inherit;cursor:pointer
}
.advanced-trigger:hover,.chooser-header:has(.advanced-menu:popover-open) .advanced-trigger{background:rgba(127,127,127,.16)}
.advanced-trigger:focus-visible{outline:2px solid var(--ops-accent);outline-offset:2px}
.advanced-trigger span{
  width:4px;height:4px;border-radius:50%;background:currentColor;
  box-shadow:0 -6px currentColor,0 6px currentColor
}
.advanced-menu{
  position:absolute;inset:62px 18px auto auto;margin:0;padding:6px 0;
  min-width:200px;max-width:calc(100% - 36px);border:0;border-radius:8px;
  background:#f7f3f5;color:#211f22;
  box-shadow:0 3px 6px rgba(0,0,0,.16),0 8px 22px rgba(0,0,0,.18)
}
.advanced-menu label{
  display:flex;align-items:center;gap:12px;min-height:48px;padding:0 16px;
  font-size:14px;cursor:pointer
}
.advanced-menu label:hover,.advanced-menu label:focus-within{background:rgba(127,127,127,.15)}
.advanced-menu input{flex:none;width:18px;height:18px;margin:0;accent-color:var(--ops-accent)}
@media(prefers-color-scheme:dark){
  .advanced-menu{background:#303034;color:#f0eef0;box-shadow:0 4px 8px rgba(0,0,0,.35),0 10px 24px rgba(0,0,0,.35)}
}
"""
    advanced_options = ""
    if any(form.get("advanced") for form in forms.values()):
        advanced_options = """
<button type="button" class="advanced-trigger" aria-label="Endpoint type options"
        popovertarget="advanced-options-menu"><span aria-hidden="true"></span></button>
<div id="advanced-options-menu" class="advanced-menu" popover>
  <label><input type="checkbox" id="show-advanced-options" autocomplete="off" autofocus> Show advanced options</label>
</div>"""
    upload_button = upload_dialog = upload_style = upload_script = ""
    if module == endpoints.HTTP_REQUEST_MODULE:
        upload_button = """<button class="package-upload-button" type="button" data-package-upload-open="http-template-upload">Upload Template</button>"""
        upload_dialog = package_upload_dialog(
            "http-template-upload", "Upload Template", "Choose an XML template to upload",
            ".xml", endpoints.HTTP_REQUEST_TEMPLATE_UPLOAD_LIMIT, "template_xml",
            error=upload_error, max_bytes=endpoints.HTTP_REQUEST_TEMPLATE_MAX_XML_BYTES,
        )
        upload_style = PACKAGE_UPLOAD_STYLE + '<link rel="stylesheet" href="/assets/fontawesome/css/all.min.css">'
        upload_script = PACKAGE_UPLOAD_SCRIPT
    body = f'<div class="chooser-header"><h2 class="title">Endpoint type</h2>{advanced_options}{upload_button}</div>'
    body += '<div class="grid">' + "".join(
        f"""<a class="card"{' data-advanced hidden' if form.get("advanced") else ''} href="/admin/endpoint-form-frame?{h(urlencode({"module": module, "type": key}))}">
            <span class="name">{h(form.get("label") or key)}</span>
            {f'<span class="desc">{render_description_html(form.get("description") or "")}</span>' if form.get("description") else ""}
        </a>"""
        for key, form in forms.items()
    ) + "</div>" + upload_dialog
    return Response(
        f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"><style>{style}</style><link rel="stylesheet" href="/assets/theme.css">{upload_style}</head><body>{body}<script>
(function() {{
  function sendHeight() {{
    const body = document.body;
    const html = document.documentElement;
    const height = body ? Math.max(body.scrollHeight, body.offsetHeight) : (html ? html.offsetHeight : 0);
    if (window.parent && window.parent !== window) {{
      window.parent.postMessage({{ type: 'ops-frame-height', height: height }}, window.location.origin);
    }}
  }}
  window.addEventListener('load', sendHeight);
  window.addEventListener('resize', sendHeight);
  const advancedToggle = document.getElementById('show-advanced-options');
  if (advancedToggle) {{
    const advancedCards = document.querySelectorAll('[data-advanced]');
    advancedToggle.addEventListener('change', function() {{
      advancedCards.forEach(card => {{ card.hidden = !advancedToggle.checked; }});
      document.getElementById('advanced-options-menu').hidePopover();
      sendHeight();
    }});
  }}
  setTimeout(sendHeight, 0);
}})();
{upload_script}
</script></body></html>""",
        mimetype="text/html",
    )


def endpoint_frame_success_redirect(message):
    session["endpoint_flash_success"] = str(message)
    target = "/admin/manage-endpoints"
    return Response(
        f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><title>Endpoint saved</title><link rel="stylesheet" href="/assets/theme.css"></head>
<body>
<script>
window.top.location.href = {json.dumps(target)};
</script>
<p>Endpoint saved. <a target="_top" href="{h(target)}">Return to Manage Endpoints</a>.</p>
</body>
</html>""",
        mimetype="text/html",
    )


def endpoint_frame_was_success(message, error, errors=None):
    message_text = str(message or "").strip()
    error_text = str(error or "").strip()
    has_errors = isinstance(errors, (list, tuple, dict, set)) and bool(errors)
    return request.method == "POST" and message_text != "" and error_text == "" and not has_errors


def run_py_file(path, extra=None):
    namespace = {}
    namespace.update(globals())
    namespace["__file__"] = str(path)
    namespace["__name__"] = "__endpoint_form__"
    if extra:
        namespace.update(extra)
    output = io.StringIO()
    with open(path, "r", encoding="utf-8-sig") as f:
        code = compile(f.read(), str(path), "exec")
    with redirect_stdout(output):
        exec(code, namespace)
    return namespace, output.getvalue()


def get_forms(registry_path):
    namespace, output = run_py_file(registry_path)
    if isinstance(namespace.get("FORMS"), dict):
        return namespace["FORMS"]
    if isinstance(namespace.get("forms"), dict):
        return namespace["forms"]
    if callable(namespace.get("forms")):
        result = namespace["forms"]()
        if isinstance(result, dict):
            return result
    return None


def response_from_output_or_result(output, result=None):
    if isinstance(result, Response):
        return result
    if isinstance(result, str):
        return Response(result, mimetype="text/html")
    if output:
        return Response(output, mimetype="text/html")
    return None


def call_handle_request(namespace, user, form_type):
    if not callable(namespace.get("handle_request")):
        return None
    try:
        return namespace["handle_request"](request, db, frame_response, user)
    except TypeError as first_error:
        try:
            return namespace["handle_request"](form_type, request, db, frame_response, user)
        except TypeError:
            try:
                return namespace["handle_request"]()
            except TypeError:
                raise first_error


def form_filename_from_entry(form_type, endpoint_form):
    raw = endpoint_form.get("file") if isinstance(endpoint_form, dict) else ""
    raw = str(raw or "").strip()
    if not raw:
        raw = form_type
    raw_path = Path(raw)
    raw_name = raw_path.name
    if raw_name != raw:
        return None
    stem = raw_path.stem if raw_path.suffix else raw_name
    if not frame_safe_name(stem):
        return None
    return f"{stem}.py"


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    if demo_mode_enabled():
        return demo_mode_iframe_html("manage-endpoints")

    module = request.args.get("module", "")
    form_type = request.args.get("type", "")

    if not frame_safe_name(module) or (form_type and not frame_safe_name(form_type)):
        return Response("Invalid endpoint form", status=400, mimetype="text/plain")

    try:
        mod = load_endpoint_web(module)
    except Exception:
        return Response("Module not found", status=404, mimetype="text/plain")
    forms_func = getattr(mod, "forms", None)
    if not callable(forms_func):
        return Response("Module has no endpoint forms", status=404, mimetype="text/plain")
    if not form_type and module == endpoints.HTTP_REQUEST_MODULE:
        upload_error = ""
        if request.method == "POST":
            try:
                mod.upload_template(request.files.get("template_xml"))
            except ValueError as exc:
                upload_error = str(exc)
            else:
                return redirect("/admin/endpoint-form-frame?" + urlencode({"module": module}), code=303)
        return chooser_response(module, forms_func(), upload_error=upload_error)

    forms = forms_func()
    if not isinstance(forms, dict):
        return Response("Endpoint forms not found", status=404, mimetype="text/plain")

    if not form_type:
        if module.casefold() == "polycom" and isinstance(forms.get("ptt"), dict):
            forms = {**forms, "ptt": {**forms["ptt"], "advanced": True}}
        if len(forms) == 1 and not next(iter(forms.values())).get("advanced"):
            form_type = next(iter(forms))
        else:
            return chooser_response(module, forms)

    endpoint_form = forms.get(form_type)
    if not isinstance(endpoint_form, dict):
        return Response("Endpoint form not found", status=404, mimetype="text/plain")

    renderer = getattr(mod, "render_form", None)
    if not callable(renderer):
        return Response("Endpoint form returned no response", status=500, mimetype="text/plain")
    return renderer(form_type, request, db, frame_response, user)
