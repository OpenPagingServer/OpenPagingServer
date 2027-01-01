from io import BytesIO

from srv.web.app import *
from srv.web import http_template_admin
from srv.web.package_upload import (
    MAX_MODULE_UPLOAD_BYTES, PACKAGE_UPLOAD_SCRIPT, PACKAGE_UPLOAD_STYLE, format_bytes,
    PACKAGE_UNINSTALL_SCRIPT, endpoint_package_lock, package_upload_dialog,
    save_uploaded_endpoint_module, uninstall_endpoint_module,
)

MODULE_SETTINGS_STYLE = r"""
body, html { margin:0; padding:0; font-family:var(--ops-ui-font, "Tahoma",sans-serif); font-weight:300; background-color:#FFF; height:100%; }
#sidebar { width:220px; background-color:var(--ops-accent); color:#FFF; height:100vh; position:fixed; top:0; left:0; display:flex; flex-direction:column; box-shadow:2px 0 8px rgba(0,0,0,0.2); transition:transform 0.3s ease; z-index:1200; }
@media (max-width:767px){ #sidebar{ transform:translateX(-100%); } #sidebar.open{ transform:translateX(0); } }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#FFF; padding:12px 20px; display:block; border-bottom:1px solid rgba(255,255,255,0.1); text-decoration:none; transition:background 0.3s; font-size:0.9em; text-align:left; box-sizing:border-box; }
#sidebar a i,.logout-btn i,.logout-btn-mobile i,.admin-only i { margin-right:8px; width:20px; }
#sidebar a:hover,#sidebar a.active{ background-color:var(--ops-accent-hover); }
.logout-btn{ background-color:#C62828; border:none; cursor:pointer; margin-top:auto; transition:background-color 0.3s; }
.logout-btn-mobile{ background-color:#C62828; border:none; cursor:pointer; transition:background-color 0.3s; display:none; }
@media(max-width:767px){ .logout-btn{ display:none; } .logout-btn-mobile{ display:block; } }
#mobile-header{ display:flex; background-color:var(--ops-accent-hover); color:#FFF; padding:calc(12px + env(safe-area-inset-top)) 16px 12px 16px; align-items:center; justify-content:space-between; position:fixed; top:0; left:0; right:0; z-index:1100; }
#mobile-header h2{ margin:0; font-size:1.1em; font-weight:400; color:#FFF; }
#mobile-header .hamburger{ font-size:1.5em; cursor:pointer; }
#overlay{ display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.3); z-index:900; }
#overlay.active{ display:block; }
#content{ margin-left:220px; padding:24px; min-height:100vh; width:calc(100% - 220px); box-sizing:border-box; transition:margin-left 0.3s ease; }
@media(max-width:767px){ #content{ margin-left:0; width:100%; padding-top:70px; } }
#content h1{ font-weight:400; }
.header-actions { display:flex; justify-content:space-between; align-items:center; margin-bottom:20px; gap:16px; flex-wrap:wrap; }
.header-actions h1{ margin:0; }
.toolbar{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
.back-link { color:var(--ops-accent); text-decoration:none; display:inline-flex; align-items:center; gap:8px; }
.button{ background:var(--ops-accent); color:#FFF; border:none; border-radius:999px; padding:10px 16px; cursor:pointer; font:inherit; display:inline-flex; align-items:center; gap:8px; text-decoration:none; box-shadow:0 1px 2px rgba(60,64,67,.25); }
.button:hover{ background:var(--ops-accent-hover); }
.button.subtle{ background:#FFF; color:var(--ops-accent); border:1px solid #DADCE0; box-shadow:none; border-radius:8px; }
.module-card{ background:#FFF; border:1px solid #EEE; border-radius:12px; box-shadow:0 2px 4px rgba(0,0,0,0.08); margin-bottom:16px; overflow:hidden; }
.module-head{ display:flex; justify-content:space-between; gap:18px; padding:18px; border-bottom:1px solid #EEE; align-items:flex-start; }
.module-title{ font-size:1.08em; font-weight:500; color:#202124; }
.module-meta{ color:#666; margin-top:5px; line-height:1.4; }
.module-controls{ display:flex; align-items:center; justify-content:flex-end; gap:10px; flex-wrap:wrap; min-width:240px; }
.module-status{ display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }
.status-pill{ display:inline-flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px; font-size:0.82em; background:#E3F2FD; color:var(--ops-accent-hover); }
.status-pill.disabled{ background:#F1F3F4; color:#5F6368; }
.status-pill.error{ background:#FCE8E6; color:#A50E0E; }
.status-pill.signed{ background:#E8F5E9; color:#1B5E20; }
.cannot-load{ color:#A50E0E; font-weight:500; }
.muted{ color:#777; font-size:0.92em; padding:18px; display:block; }
.success{ background:#E8F5E9; border:1px solid #A5D6A7; color:#1B5E20; padding:12px; border-radius:8px; margin-bottom:16px; }
.error{ background:#FFEBEE; border:1px solid #EF9A9A; color:#B71C1C; padding:12px; border-radius:8px; margin-bottom:16px; }
.module-settings-button,.toggle-button{ background:transparent; color:var(--ops-accent); border:1px solid var(--ops-accent); border-radius:8px; padding:9px 12px; cursor:pointer; font:inherit; display:inline-flex; align-items:center; gap:7px; text-decoration:none; min-height:38px; box-sizing:border-box; }
.module-settings-button:hover{ background:rgba(200,101,76,0.08); }
.toggle-button.enabled{ color:#C62828; border-color:#C62828; }
.toggle-button.enabled:hover{ background:rgba(198,40,40,0.08); }
.toggle-button.disabled:hover{ background:rgba(200,101,76,0.08); }
@media(max-width:767px){ .module-head{ display:grid; grid-template-columns:1fr; } .module-controls{ justify-content:flex-start; min-width:0; } }
@media(min-width:768px){ #mobile-header{ display:none; } }
@media(prefers-color-scheme:dark){
body,html{ background-color:#121212; color:#E0E0E0; }
#sidebar{ background-color:#424242; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#E0E0E0; }
#sidebar a.active,#sidebar a:hover{ background-color:#505050; }
#mobile-header{ background-color:#424242; }
#content{ background-color:#121212; }
.back-link{ color:var(--ops-accent); }
.button{ background:var(--ops-accent); color:#FFF; }
.button:hover{ background:var(--ops-accent-hover); }
.button.subtle{ background:transparent; color:var(--ops-accent); border-color:var(--ops-accent); }
.module-card{ border-color:#333; background:#1E1E1E; }
.module-head{ border-bottom-color:#333; }
.module-title{ color:#EDEDED; }
.module-meta,.muted{ color:#BBB; }
.module-settings-button,.toggle-button.disabled{ color:var(--ops-accent); border-color:var(--ops-accent); }
.module-settings-button:hover{ background:rgba(200,101,76,0.1); }
.toggle-button.enabled{ color:#EF9A9A; border-color:#EF9A9A; }
.toggle-button.enabled:hover{ background:rgba(244,67,54,0.12); }
.toggle-button.disabled:hover{ background:rgba(200,101,76,0.1); }
.status-pill{ background:rgba(200,101,76,.14); color:var(--ops-accent); }
.status-pill.disabled{ background:#2A2A2A; color:#9AA0A6; }
.status-pill.error{ background:#3B1515; color:#FFCDD2; }
.status-pill.signed{ background:#14351A; color:#C8E6C9; }
.cannot-load{ color:#FFCDD2; }
.success{ background:#14351A; border-color:#2E7D32; color:#C8E6C9; }
.error{ background:#3B1515; border-color:#6D2A2A; color:#FFCDD2; }
}
"""

def module_has_render_settings(module):
    try:
        mod = load_endpoint_web(module)
        return getattr(mod, "render_settings", None) is not None
    except Exception:
        return False


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    if demo_mode_enabled():
        return demo_mode_page("Manage Endpoint Modules", legacy_user_context(user), "endpoints", "manage-endpoints")
    modules = endpoint_module_catalog()
    template_web = endpoints.BuiltinHttpRequestWeb()
    template_csrf = session.setdefault("http_template_csrf", secrets.token_urlsafe(32))
    uninstall_csrf = session.setdefault("endpoint_uninstall_csrf", secrets.token_urlsafe(32))
    template_actions = {"upload_http_template", "build_http_template", "delete_http_template"}
    template_values = {}
    wizard_error = upload_error = delete_error = ""
    messages = []
    errors = []
    template_notice = session.pop("http_template_notice", "")
    uninstall_notice = session.pop("endpoint_uninstall_notice", "")
    if uninstall_notice:
        messages.append(uninstall_notice)
    if request.method == "POST":
        action = request.form.get("action", "")
        if action in template_actions:
            token = request.form.get("template_csrf", "")
            if not hmac.compare_digest(template_csrf.encode(), token.encode()):
                return Response("Invalid template request.", status=403, mimetype="text/plain")
        if action == "uninstall_module" and not hmac.compare_digest(
            uninstall_csrf.encode(), request.form.get("uninstall_csrf", "").encode(),
        ):
            abort(403)
        try:
            if action in template_actions:
                if action == "upload_http_template":
                    title = template_web.upload_template(request.files.get("template_xml"))
                    session["http_template_notice"] = f"{title} uploaded."
                elif action == "build_http_template":
                    template_values = http_template_admin.wizard_values(request.form)
                    raw = http_template_admin.build_template(template_values)
                    title = template_web.save_template(raw)
                    session["http_template_notice"] = f"{title} saved."
                    filename = secure_filename(title)[:120].rstrip("._") or "http-template"
                    if not filename.lower().endswith(".xml"):
                        filename += ".xml"
                    response = send_file(
                        BytesIO(raw), mimetype="application/xml", as_attachment=True, download_name=filename,
                    )
                    response.headers["Cache-Control"] = "private, no-store"
                    return response
                else:
                    template_web.delete_template(request.form.get("template_id", ""))
                    session["http_template_notice"] = "HTTP template deleted."
                return redirect("/admin/endpoint-module-settings#http-templates", code=303)
            elif action == "upload_module":
                _, display_name = save_uploaded_endpoint_module(request.files.get("module_file"))
                messages.append(f"{display_name} uploaded.")
                modules = endpoint_module_catalog()
            elif action == "uninstall_module":
                module = request.form.get("module", "")
                uninstall_endpoint_module(module)
                display_name = modules.get(module, {}).get("name") or module
                notice = f"{display_name} uninstalled."
                if not endpoint_ipc("SYNC_ENDPOINT_MODULES").get("ok"):
                    notice += " The endpoint service could not be notified."
                session["endpoint_uninstall_notice"] = notice
                return redirect("/admin/endpoint-module-settings", code=303)
            elif action == "toggle_module":
                module = request.form.get("module", "")
                with endpoint_package_lock:
                    package = endpoints.discover_endpoint_modules().get(module)
                    if module not in modules or not package:
                        raise RuntimeError("Invalid module action.")
                    if not endpoints.endpoint_module_can_load(package):
                        raise RuntimeError("This module cannot be loaded.")
                    states = endpoint_module_state_map(modules)
                    enabled = not bool(states.get(module))
                    execute(
                        "INSERT INTO endpointmodulesloaded (`dir`, enabled) VALUES (%s,%s) ON DUPLICATE KEY UPDATE enabled=VALUES(enabled)",
                        (module, "true" if enabled else "false"),
                    )
                messages.append(f"{modules[module].get('name') or module} {'enabled' if enabled else 'disabled'}.")
                modules = endpoint_module_catalog()
            else:
                raise RuntimeError("Invalid module action.")
        except Exception as exc:
            if action == "build_http_template":
                wizard_error = str(exc)
                if request.accept_mimetypes.best_match(("text/html", "application/json")) == "application/json":
                    return jsonify(error=wizard_error), 422 if isinstance(exc, ValueError) else 500
            elif action == "upload_http_template":
                upload_error = str(exc)
            elif action == "delete_http_template":
                delete_error = str(exc)
            else:
                errors.append(str(exc))
    notices = "".join(f'<div class="success">{h(message)}</div>' for message in messages)
    notices += "".join(f'<div class="error">{h(error)}</div>' for error in errors)
    installed = endpoints.discover_endpoint_packages()
    cards = ""
    for module, module_info in modules.items():
        is_enabled = bool(module_info.get("enabled"))
        can_load = bool(module_info.get("can_load", True))
        settings_link = ""
        if can_load and module_info.get("has_settings_page") and module_has_render_settings(module):
            settings_link = f"""<a class="module-settings-button" href="/admin/endpoint-module-settings-configure?{h(urlencode({"module": module}))}">
                            <i class="fa-solid fa-sliders"></i> Module Settings
                        </a>"""
        signature_state = str(module_info.get("signature_state") or "").lower()
        if signature_state == "unpacked":
            signature_html = ""
        elif module_info.get("trusted"):
            signature_html = f'<span class="status-pill signed"><i class="fa-solid fa-circle-check"></i>{h(module_info.get("signature_label") or "Signed by CA")}</span>'
        elif signature_state == "untrusted":
            signature_html = f'<span class="status-pill error"><i class="fa-solid fa-circle-question"></i>{h(module_info.get("load_error") or "No installed CA trusts this module. Refer to the developer for information.")}</span>'
        else:
            signature_html = f'<span class="status-pill error"><i class="fa-solid fa-ban"></i>{h(module_info.get("load_error") or "This module is unsigned and cannot be verified")}</span>'
        status_html = f"""<div class="module-status">
                    {signature_html}
                    {f'<span class="status-pill disabled"><i class="fa-solid fa-toggle-off"></i> Disabled</span>' if can_load and not is_enabled else ''}
                    {f'<span class="status-pill"><i class="fa-solid fa-plug-circle-check"></i> Loaded</span>' if module_info.get("loaded") else ''}
                </div>"""
        description = f'<div class="module-meta">{h(module_info.get("description") or "")}</div>' if module_info.get("description") else ""
        version = f' - Version {h(module_info.get("version"))}' if module_info.get("version") else ""
        developer = h(module_info.get("developer") or module_info.get("author") or module_info.get("maintainer") or "Unknown Developer")
        if signature_state == "unpacked":
            developer = ""
        controls = ""
        if can_load:
            controls = f"""{settings_link}
                    <form method="post">
                        <input type="hidden" name="action" value="toggle_module">
                        <input type="hidden" name="module" value="{h(module)}">
                        <button class="toggle-button {'enabled' if is_enabled else 'disabled'}" type="submit">
                            <i class="fa-solid {'fa-toggle-on' if is_enabled else 'fa-toggle-off'}"></i>
                            {'Disable' if is_enabled else 'Enable'}
                        </button>
                    </form>"""
        else:
            controls = '<span class="cannot-load">This module cannot be loaded</span>'
        if module in installed and module.casefold() not in endpoints.BUILTIN_ENDPOINT_MODULES:
            controls += f"""<form method="post"
                data-uninstall-confirm="Uninstall this endpoint module? Its configured endpoints will be kept and cannot be used until the module is reinstalled and enabled.">
                <input type="hidden" name="action" value="uninstall_module">
                <input type="hidden" name="module" value="{h(module)}">
                <input type="hidden" name="uninstall_csrf" value="{h(uninstall_csrf)}">
                <button class="toggle-button enabled" type="submit">
                    <i class="fa-solid fa-trash"></i> Uninstall
                </button>
            </form>"""
        cards += f"""<section class="module-card" id="module-{h(module)}">
            <div class="module-head">
                <div>
                    <div class="module-title">{h(module_info.get("name") or module)}</div>
                    <div class="module-meta">{developer}{f' - {h(module_info.get("input_type"))}' if developer and module_info.get("input_type") else ''}{version}</div>
                    {description}
                    {status_html}
                </div>
                <div class="module-controls">
                    <div data-market-module="{h(module)}" hidden>
                        <span class="status-pill"><i class="fa-solid fa-rotate" aria-hidden="true"></i> Update available</span>
                        <a class="module-settings-button" href="/admin/marketplace?view=updates">View</a>
                    </div>
                    {controls}
                </div>
            </div>
        </section>"""
    if not cards:
        cards = '<p class="muted">No endpoint modules found.</p>'
    upload_modal = package_upload_dialog(
        "upload-modal", "Upload endpoint module", "Choose an endpoint module package",
        ".opsepm", format_bytes(MAX_MODULE_UPLOAD_BYTES), "module_file",
        f'<input type="hidden" name="action" value="upload_module">'
        f'<input type="hidden" name="MAX_FILE_SIZE" value="{MAX_MODULE_UPLOAD_BYTES}">',
    )
    template_section = http_template_admin.render_section(
        template_web.templates(), template_csrf, values=template_values,
        wizard_error=wizard_error, upload_error=upload_error, delete_error=delete_error, notice=template_notice,
    )
    content = f"""{PACKAGE_UPLOAD_STYLE}
    <div class="header-actions">
        <h1>Manage Endpoint Modules</h1>
        <div class="toolbar">
            <button class="package-upload-button" type="button" data-package-upload-open="upload-modal"><i class="fa-solid fa-upload"></i> Upload</button>
            <a class="back-link" href="/admin/marketplace?type=opsepm"><i class="fa-solid fa-store"></i> Marketplace</a>
            <a class="back-link" href="/admin/manage-endpoints"><i class="fa-solid fa-arrow-left"></i> Back</a>
        </div>
    </div>
    {notices}
    {cards}
    {upload_modal}
    {template_section}"""
    return legacy_page(
        "Manage Endpoint Modules", legacy_user_context(user), "endpoints",
        MODULE_SETTINGS_STYLE + http_template_admin.STYLE, content,
        http_template_admin.SCRIPT + PACKAGE_UPLOAD_SCRIPT + PACKAGE_UNINSTALL_SCRIPT,
    )
