"""Administration and host-rendered plugin pages."""
import base64
import hmac
import re
import secrets
import tarfile
import xml.etree.ElementTree as ET
from functools import lru_cache
from zoneinfo import available_timezones

from flask import abort, current_app, g, jsonify, redirect, request, send_file, session, url_for

from srv import plugins
from srv.web.app import (
    current_user, demo_mode_enabled, demo_mode_page, guest_receiver_enabled, h, legacy_guest_context,
    legacy_page, legacy_user_context, require_user,
)
from srv.web.package_upload import (
    PACKAGE_UNINSTALL_SCRIPT, PACKAGE_UPLOAD_SCRIPT, PACKAGE_UPLOAD_STYLE, package_upload_dialog,
)
from srv.web.pages.admin.settings.common import SETTINGS_STYLE

PLUGIN_STYLE = '<link rel="stylesheet" href="/assets/plugins.css">'
PERMISSION_ICONS = {
    "local_network": "network-wired", "internet": "globe", "sip": "phone",
    "broadcast_view": "eye", "broadcast_manage": "tower-broadcast",
    "assets": "folder", "usb": "usb", "sound_card": "volume-high", "code_patches": "code",
    "filesystem": "folder-open", "sql": "database", "shell": "terminal",
}
PLUGIN_TRUST_NOTICE = (
    '<p class="plugin-trust-notice">Before accepting, ensure that you trust this module and it\'s developer. '
    'For open source modules, review the source code before running</p>'
)
WARNING_SCRIPT = PACKAGE_UPLOAD_SCRIPT + PACKAGE_UNINSTALL_SCRIPT + """
document.querySelectorAll('[data-plugin-dialog]').forEach(button => {
    button.addEventListener('click', () => document.getElementById(button.dataset.pluginDialog).showModal());
});
document.querySelectorAll('[data-plugin-close]').forEach(button => {
    button.addEventListener('click', () => button.closest('dialog').close());
});
document.querySelectorAll('[data-plugin-warning]').forEach(box => {
    const confirmation = box.form.querySelector('[data-confirmation="' + box.value + '"]');
    box.addEventListener('change', () => {
        if (box.checked && !window.confirm(box.dataset.pluginWarning)) box.checked = false;
        confirmation.disabled = !box.checked;
    });
});
document.querySelector('.plugin-consent-dialog[data-plugin-open]')?.showModal();
"""


def csrf_input():
    token = session.setdefault("plugin_csrf", secrets.token_urlsafe(32))
    return f'<input type="hidden" name="plugin_csrf" value="{h(token)}">'


def check_csrf():
    expected = session.get("plugin_csrf", "")
    supplied = request.form.get("plugin_csrf", "")
    if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
        abort(403)


def management_action():
    check_csrf()
    operation = request.form.get("plugin_operation")
    if operation == "upload":
        upload = request.files.get("plugin_bundle")
        if upload is None or not (upload.filename or "").lower().endswith(".opsplugin"):
            raise ValueError("Select an .opsplugin file.")
        plugins.upload(upload.stream.read())
        return
    if operation == "uninstall":
        plugins.uninstall(request.form.get("plugin_id", ""), request.form.get("plugin_digest", ""))
        return redirect("/admin/settings/features#plugins", code=303)
    if operation not in {"enable", "disable", "download_patch"}:
        abort(400)
    package, state = plugins.load(request.form.get("plugin_id", ""))
    if not package or request.form.get("plugin_digest") != package.digest:
        raise ValueError("The plugin package changed. Review its permissions before continuing.")
    if operation == "download_patch":
        import io

        grants = plugins.active_grants(package, state) or set()
        plugins.require(grants, "code_patches")
        name = request.form.get("patch_name", "")
        if name not in package.patches:
            abort(404)
        response = send_file(io.BytesIO(package.patches[name]), mimetype="application/octet-stream",
                             as_attachment=True, download_name=name)
        response.cache_control.no_store = True
        return response
    grants = None
    if operation == "enable":
        grants = set(request.form.getlist("plugin_permission")) | plugins.required_permissions(package)
    plugins.set_consent(package, grants, set(request.form.getlist("plugin_confirmed")))


def icon(name):
    style = "fa-brands" if name == "usb" else "fa-solid"
    return f'<i class="{style} fa-{name}" aria-hidden="true"></i>'


def png_icon(data, size=None):
    encoded = base64.b64encode(data).decode("ascii")
    dimensions = f' width="{size}" height="{size}"' if size else ""
    return f'<img src="data:image/png;base64,{encoded}" alt=""{dimensions}>'


def permissions_html(package, active):
    required = plugins.required_permissions(package)
    selected = active if active is not None else {
        key for key in package.permissions if not plugins.dangerous_permission(package, key)
    }
    rows = []
    for key, (label, _requirable, _dangerous) in plugins.PERMISSIONS.items():
        if key not in package.permissions:
            continue
        mandatory = key in required
        checked = mandatory or key in selected
        attrs = (" checked" if checked else "") + (" disabled" if mandatory else "")
        dangerous = plugins.dangerous_permission(package, key)
        warning_text = plugins.DANGEROUS_WARNING
        if key == "code_patches":
            warning_text += "\n\n" + plugins.CODE_PATCH_WARNING
        warning = f' data-plugin-warning="{h(warning_text)}"' if dangerous else ""
        confirmation = ""
        if dangerous:
            disabled = "" if checked else " disabled"
            confirmation = (f'<input type="hidden" name="plugin_confirmed" value="{key}"'
                            f' data-confirmation="{key}"{disabled}>')
        details = ["Required"] if mandatory else []
        if key == "usb":
            if package.usb_all:
                details.append("All USB devices")
            else:
                details.append(", ".join(f"{vendor:04x}:{product:04x}" for vendor, product in sorted(package.usb_devices)))
        if key == "code_patches" and package.patches:
            details.append(", ".join(package.patches))
        detail_html = "".join(f"<small>{h(detail)}</small>" for detail in details)
        if key == "code_patches":
            detail_html += f'<small class="plugin-permission-risk">{h(plugins.CODE_PATCH_WARNING)}</small>'
        rows.append(f"""
        <label class="plugin-permission md-checkbox-container">
            <input type="checkbox" name="plugin_permission" value="{key}"{attrs}{warning}>
            <span class="md-checkmark" aria-hidden="true"></span>
            <span class="plugin-permission-icon">{icon(PERMISSION_ICONS[key])}</span>
            <span><strong>{h(label)}</strong>{detail_html}</span>
        </label>{confirmation}""")
    return "".join(rows) or "<p>This plugin requests no permissions.</p>"


def dialog(identifier, title, content, *, style="", open_on_load=False):
    return f"""
    <dialog class="plugin-dialog{style}" id="{identifier}" aria-labelledby="{identifier}-title"{' data-plugin-open' if open_on_load else ''}>
        <div class="plugin-dialog-head">
            <h3 id="{identifier}-title">{h(title)}</h3>
            <button type="button" class="plugin-close" data-plugin-close aria-label="Close">×</button>
        </div>
        {content}
    </dialog>"""


def uninstall_form(fields):
    return f"""<form method="post" data-uninstall-confirm="Uninstall this plugin? Its saved data will be kept.">
        {fields}
        <button class="plugin-button plugin-disable" name="plugin_operation" value="uninstall">
            {icon("trash")} Uninstall
        </button>
    </form>"""


def management_html(error="", *, review_plugin=""):
    packages, states, errors = plugins.catalog()
    cards = []
    csrf = csrf_input()
    for index, package in enumerate(sorted(packages.values(), key=lambda entry: (entry.name.casefold(), entry.key))):
        active = plugins.active_grants(package, states.get(package.key))
        enabled = active is not None
        fields = (f'{csrf}<input type="hidden" name="plugin_id" value="{h(package.key)}">'
                  f'<input type="hidden" name="plugin_digest" value="{h(package.digest)}">')
        links = ""
        disable = ""
        if enabled:
            links = '<div class="plugin-pages">' + "".join(
                f'<a data-demo-settings-action href="{h(url_for("plugin_page", plugin_id=package.key, slug=slug))}">'
                f'{icon("arrow-up-right-from-square")}{h(title)}</a>' for slug, title in package.pages.items()
                if slug not in package.unlisted_pages
            ) + "</div>"
            if "code_patches" in active and package.patches:
                buttons = "".join(
                    f'<button class="plugin-button" name="patch_name" value="{h(name)}">'
                    f'{icon("download")} {h(name)}</button>' for name in package.patches
                )
                links += (f'<form class="plugin-pages" method="post">{fields}'
                          f'<input type="hidden" name="plugin_operation" value="download_patch">{buttons}</form>')
            disable = f'<form method="post">{fields}<button class="plugin-button plugin-disable" name="plugin_operation" value="disable">{icon("toggle-on")} Disable</button></form>'
        sip_notice = ""
        if active and "sip" in active and plugins.SIP_CONTROL_GRANT not in active:
            sip_notice = "<p>Save permissions again to authorize outbound calls and SIP trigger management.</p>"
        consent = dialog(f"plugin-consent-{index}", f"{package.name} would like permission to...", f"""
            <form method="post">
                {fields}
                <div class="plugin-dialog-body">{sip_notice}{permissions_html(package, active)}</div>
                <div class="plugin-dialog-actions">
                    {PLUGIN_TRUST_NOTICE if not enabled else ''}
                    <button class="plugin-button" type="button" data-plugin-close>{"Cancel" if enabled else "Decline"}</button>
                    <button class="plugin-button primary" name="plugin_operation" value="enable">
                        {"Save permissions" if enabled else "Accept"}
                    </button>
                </div>
            </form>""", style=" plugin-consent-dialog", open_on_load=package.key == review_plugin)
        state = "Enabled" if enabled else "Disabled"
        metadata = " - ".join(part for part in (
            package.developer, f"Version {package.version}" if package.version else ""
        ) if part)
        metadata_html = f'<div class="plugin-card-meta">{h(metadata)}</div>' if metadata else ""
        description_html = f'<div class="plugin-card-meta">{h(package.description)}</div>' if package.description else ""
        artwork = png_icon(package.icon) if package.icon else icon(package.icon_name or "puzzle-piece")
        icon_style = f' style="color: {package.icon_color}"' if package.icon_color else ""
        signer_style = "signed" if package.signer != "Developer mode" else "disabled"
        signer_icon = "circle-check" if signer_style == "signed" else "shield-halved"
        cards.append(f"""
        <article class="plugin-card">
            <div class="plugin-card-head">
                <div class="plugin-card-details">
                    <span class="plugin-icon"{icon_style}>{artwork}</span>
                    <div class="plugin-card-title">
                        <h3>{h(package.name)}</h3>
                        {metadata_html}{description_html}
                        <div class="plugin-chips">
                            <span class="plugin-chip {signer_style}">{icon(signer_icon)}{h(package.signer)}</span>
                            <span class="plugin-chip {'enabled' if enabled else 'disabled'}">{icon("plug-circle-check" if enabled else "toggle-off")}{state}</span>
                        </div>
                    </div>
                </div>
                <div class="plugin-toolbar">
                    {disable}
                    {uninstall_form(fields) if states.get(package.key, {}).get("bundle") is not None else ""}
                    <button class="plugin-button{'' if enabled else ' plugin-enable'}" type="button" data-demo-settings-action data-plugin-dialog="plugin-consent-{index}">
                        {f'{icon("shield-halved")} Permissions' if enabled else 'Enable'}
                    </button>
                </div>
            </div>
            {links}
        </article>{consent}""")
    for plugin_id, state in sorted(states.items()):
        if plugin_id not in packages and state["bundle"] is not None:
            fields = (f'{csrf}<input type="hidden" name="plugin_id" value="{h(plugin_id)}">'
                      f'<input type="hidden" name="plugin_digest" value="{h(state["digest"])}">')
            cards.append(f"""<article class="plugin-card">
                <div class="plugin-card-head">
                    <div class="plugin-card-title"><h3>{h(plugin_id)}</h3></div>
                    <div class="plugin-toolbar">{uninstall_form(fields)}</div>
                </div>
            </article>""")
    messages = "".join(f'<p class="plugin-error" role="alert">{h(message)}</p>' for message in [error, *errors] if message)
    upload = package_upload_dialog(
        "plugin-upload", "Upload plugin", "Choose a signed plugin package",
        ".opsplugin", "", "plugin_bundle",
        f'{csrf}<input type="hidden" name="plugin_operation" value="upload">',
    )
    return f"""
    {PLUGIN_STYLE}
    {PACKAGE_UPLOAD_STYLE}
    <section class="plugin-management" id="plugins">
        <div class="plugin-management-head">
            <h2>Plugins</h2>
            <div class="actions">
                <a class="package-upload-button" href="/admin/marketplace?type=opsplugin">{icon("store")} Marketplace</a>
                <button class="package-upload-button" type="button" data-demo-settings-action data-package-upload-open="plugin-upload">{icon("upload")} Upload</button>
            </div>
        </div>
        {messages}
        {''.join(cards) or '<p class="plugin-empty">No plugins available.</p>'}
        {upload}
    </section>"""


def sidebar_links(user, active):
    if demo_mode_enabled():
        return []
    packages, states, _ = plugins.catalog(enabled_only=True)
    role = plugins.user_principals(user)[0] if user else "guest"
    grants = plugins.user_grants(user) if role in {"user", "receiver"} and any(p.sidebar for p in packages.values()) else set()
    links = []
    for package in sorted(packages.values(), key=lambda item: (item.name.casefold(), item.key)):
        if plugins.active_grants(package, states.get(package.key)) is None:
            continue
        for slug, (label, roles, artwork) in package.sidebar.items():
            if role in roles and plugins.page_allowed(package, slug, role, grants):
                identifier = f"plugin:{package.key}:{slug}"
                selected = ' class="active" aria-current="page"' if active == identifier else ""
                href = url_for("plugin_page", plugin_id=package.key, slug=slug)
                image = png_icon(artwork, 18) if isinstance(artwork, bytes) else icon(artwork or "puzzle-piece")
                links.append(f'<a href="{h(href)}"{selected}><span class="nav-icon">{image}</span>'
                             f'<span class="nav-label">{h(label)}</span></a>')
    return links


def dashboard_widget_templates(user):
    if demo_mode_enabled() or getattr(g, "ops_soft_logout", False):
        return ""
    packages, states, _ = plugins.catalog(enabled_only=True)
    role = plugins.user_principals(user)[0]
    grants = plugins.user_grants(user) if role != "admin" and any(p.widgets for p in packages.values()) else set()
    templates = []
    for package in sorted(packages.values(), key=lambda item: (item.name.casefold(), item.key)):
        if plugins.active_grants(package, states.get(package.key)) is None:
            continue
        for slug, title in package.widgets.items():
            if not plugins.widget_allowed(package, slug, role, grants):
                continue
            identifier = f"plugin:{package.key}:{slug}"
            url = url_for("dashboard_plugin_widget", plugin_id=package.key, slug=slug)
            templates.append(f'<template data-widget-type="{h(identifier)}" data-widget-title="{h(title)}" '
                             f'data-widget-plugin="{h(package.name)}" data-widget-url="{h(url)}">'
                             '<p role="status">Loading widget…</p></template>')
    return "".join(templates)


ACTION_ERRORS = (ValueError, OSError, ET.ParseError, tarfile.TarError, EOFError)


@lru_cache(maxsize=1)
def timezone_options():
    zones = available_timezones() | {"UTC"}
    return tuple((zone, zone.replace("_", " ")) for zone in sorted(zones)
                 if not zone.startswith(("posix/", "right/")) and zone not in {"localtime", "posixrules"})


def choice_options(field):
    options = field.get("options")
    if not isinstance(options, list):
        return ()
    return tuple(
        (value, label[:150]) for option in options[:300]
        if isinstance(option, dict)
        and isinstance(value := option.get("value"), str) and 1 <= len(value) <= 100
        and isinstance(label := option.get("label"), str)
    )


def location_field(field):
    latitude = h(field.get("latitude", ""))
    longitude = h(field.get("longitude", ""))
    return f"""
    <fieldset class="plugin-location" data-plugin-location>
        <legend>Location</legend>
        <div class="plugin-coordinates">
            <label class="plugin-field">Latitude
                <input type="number" name="field_latitude" value="{latitude}" min="-89.999999" max="89.999999" step="any" data-latitude required>
            </label>
            <label class="plugin-field">Longitude
                <input type="number" name="field_longitude" value="{longitude}" min="-180" max="180" step="any" data-longitude required>
            </label>
        </div>
        <div class="plugin-map">
            <canvas tabindex="0" aria-label="Location map. Use arrow keys to pan and Enter to select the center.">
                Enter latitude and longitude in the fields above.
            </canvas>
            <div class="plugin-map-controls">
                <button type="button" data-map-zoom="in" aria-label="Zoom in">{icon("plus")}</button>
                <button type="button" data-map-zoom="out" aria-label="Zoom out">{icon("minus")}</button>
            </div>
            <span class="plugin-map-credit">© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a></span>
        </div>
        <p class="plugin-field-help" data-map-status aria-live="polite"></p>
    </fieldset>"""


def page_action(result, package, *, allow_assets=False):
    action = result.get("action")
    if not isinstance(action, dict):
        return ""
    if allow_assets and action.get("layout") == "message":
        from srv.web.plugin_message_form import render_message_action

        return render_message_action(action, package, csrf_input())
    fields = []
    items = action.get("fields")
    if isinstance(items, list):
        for field in items[:16]:
            if not isinstance(field, dict):
                continue
            name = field.get("id")
            if not isinstance(name, str) or not plugins.IDENTIFIER.fullmatch(name):
                continue
            label = h(field.get("label", name))
            kind = field.get("type")
            value = field.get("value", "")
            if kind == "heading":
                fields.append(f'<h2 class="plugin-form-heading">{label}</h2>')
                continue
            if kind == "location":
                fields.append(location_field(field))
                continue
            if kind == "asset":
                asset_kind = field.get("asset")
                if not allow_assets or asset_kind not in ("audio", "icon", "image"):
                    continue
                options = tuple((item, item) for item in plugins.broadcast_asset_names(asset_kind))
                if asset_kind == "audio":
                    kind = "multiselect"
                else:
                    options = (("", "None"), *options)
                    kind = "select"
            else:
                options = choice_options(field)
            if kind == "multiselect":
                selected = {item for item in value if isinstance(item, str)} if isinstance(value, list) else set()
                choices = []
                for key, title in options:
                    checked = " checked" if key in selected else ""
                    choices.append(
                        f'<label class="md-checkbox-container"><input type="checkbox" name="field_{name}" value="{h(key)}"{checked}>'
                        f'<span class="md-checkmark" aria-hidden="true"></span><span>{h(title)}</span></label>'
                    )
                placeholder = "Choose audio files" if field.get("type") == "asset" else "Choose groups"
                fields.append(
                    f'<fieldset class="plugin-multiselect" data-plugin-multiselect data-empty-label="{placeholder}"><legend>{label}</legend>'
                    f'<input type="hidden" name="plugin_multiselect" value="{name}">'
                    f'<details><summary><span data-plugin-selection>{placeholder}</span>'
                    '<i class="fa-solid fa-chevron-down" aria-hidden="true"></i></summary>'
                    f'<div class="plugin-multiselect-options">{"".join(choices) or "<p>No options available.</p>"}</div>'
                    '</details></fieldset>'
                )
                continue
            if kind in ("select", "timezone"):
                if kind == "timezone":
                    options = timezone_options()
                options_html = "".join(
                    f'<option value="{h(key)}"{" selected" if key == value else ""}>{h(title)}</option>'
                    for key, title in options
                )
                control = f'<select name="field_{name}">{options_html}</select>'
            else:
                maximum = field.get("maxlength")
                maximum = maximum if type(maximum) is int and 1 <= maximum <= 4096 else 4096
                if kind == "textarea":
                    control = f'<textarea name="field_{name}" rows="3" maxlength="{maximum}">{h(value)}</textarea>'
                else:
                    control = f'<input name="field_{name}" value="{h(value)}" maxlength="{maximum}">'
            fields.append(f'<label class="plugin-field">{label}{control}</label>')
    return (f'<form method="post" class="plugin-form">{csrf_input()}'
            f'<input type="hidden" name="plugin_digest" value="{h(package.digest)}">'
            f'{"".join(fields)}<div class="plugin-form-actions"><button type="submit">'
            f'{h(action.get("label", "Submit"))}</button></div></form>')


def page_summary(result):
    entries = result.get("summary")
    if not isinstance(entries, list):
        return ""
    cards = []
    for item in entries[:8]:
        if not isinstance(item, dict):
            continue
        label, value, detail = item.get("label"), item.get("value"), item.get("detail")
        if not isinstance(label, str) or not isinstance(value, str):
            continue
        detail_html = f'<span class="overview-summary-detail">{h(detail[:200])}</span>' if isinstance(detail, str) and detail else ""
        cards.append(f'<div class="overview-summary-item"><span class="overview-summary-label">{h(label[:80])}</span>'
                     f'<strong>{h(value[:160])}</strong>{detail_html}</div>')
    return f'<div class="overview-summary-grid plugin-overview-summary">{"".join(cards)}</div>' if cards else ""


def page_content(result, package, role, grants):
    paragraphs = result.get("paragraphs")
    content = "".join(f"<p>{h(item)}</p>" for item in paragraphs[:64] if isinstance(item, str)) \
        if isinstance(paragraphs, list) else ""
    links = result.get("links")
    if isinstance(links, list):
        for target in links[:8]:
            if isinstance(target, str) and target in package.pages and plugins.page_allowed(package, target, role, grants):
                url = url_for("plugin_page", plugin_id=package.key, slug=target)
                content += f'<p><a href="{h(url)}">{h(package.pages[target])}</a></p>'
    return content


def handle_dashboard_widget(plugin_id, slug):
    user = require_user()
    if not isinstance(user, dict):
        return user
    if getattr(g, "ops_soft_logout", False):
        abort(403)
    if demo_mode_enabled():
        abort(404)
    package, state = plugins.load(plugin_id)
    if not package or slug not in package.widgets:
        abort(404)
    grants = plugins.active_grants(package, state)
    if grants is None:
        abort(404)
    role = plugins.user_principals(user)[0]
    user_grants = plugins.user_grants(user) if role != "admin" else set()
    if not plugins.widget_allowed(package, slug, role, user_grants):
        abort(403)
    permissions = sorted(permission for permission in package.user_permissions
                         if role == "admin" or (package.key, package.digest, permission) in user_grants)
    try:
        result = plugins.run(package, grants, {
            "widget": slug, "method": "GET", "fields": {},
            "user": {"role": role, "permissions": permissions},
        }, administrator=role == "admin")
        content = page_summary(result) + page_content(result, package, role, user_grants)
        refresh = result.get("refresh_seconds")
        if type(refresh) is not int or not 15 <= refresh <= 300:
            refresh = 60
        response = jsonify(html=content or '<p>No content available.</p>', refresh_seconds=refresh)
    except Exception:
        current_app.logger.exception("Plugin widget failed for %s:%s", package.key, slug)
        response = jsonify(error="This widget could not be loaded.")
        response.status_code = 500
    response.cache_control.no_store = True
    return response


def page_toolbar(result, package, role, grants):
    def link(item, *, menu=False):
        if not isinstance(item, dict):
            return ""
        target = item.get("page")
        if not isinstance(target, str) or target not in package.pages or not plugins.page_allowed(package, target, role, grants):
            return ""
        glyph = item.get("icon")
        if isinstance(glyph, str):
            glyph = glyph.removeprefix("fa-")
        artwork = icon(glyph) if isinstance(glyph, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", glyph) else ""
        label = item.get("label")
        label = h(label[:100] if isinstance(label, str) and label.strip() else package.pages[target])
        url = h(url_for("plugin_page", plugin_id=package.key, slug=target))
        if menu:
            return f'<a href="{url}">{artwork}{label}</a>'
        icon_only = artwork and item.get("icon_only") is True
        attributes = f' aria-label="{label}" title="{label}"' if icon_only else ""
        return f'<a class="overview-settings" href="{url}"{attributes}>{artwork}{"" if icon_only else label}</a>'

    buttons = result.get("toolbar")
    buttons = buttons[:8] if isinstance(buttons, list) else []
    settings = result.get("settings_page")
    if role == "admin" and isinstance(settings, str) and not any(
        isinstance(item, dict) and item.get("page") == settings for item in buttons
    ):
        buttons.append({"page": settings, "icon": "gear", "icon_only": True})
    actions = "".join(link(item) for item in buttons)
    menu = result.get("menu")
    if isinstance(menu, list):
        links = "".join(link(item, menu=True) for item in menu[:16])
        if links:
            actions += (f'<details class="plugin-toolbar-menu" data-plugin-toolbar-menu>'
                        f'<summary class="overview-settings" aria-label="More actions" title="More actions">{icon("ellipsis-vertical")}</summary>'
                        f'<div class="plugin-toolbar-menu-links">{links}</div></details>')
    return f'<div class="plugin-overview-toolbar">{actions}</div>' if actions else ""


def page_navigation(result, package, slug, role, grants):
    def entries(items):
        if not isinstance(items, list):
            return
        for item in items[:16]:
            if not isinstance(item, dict):
                continue
            page = item.get("page")
            if (not isinstance(page, str) or page not in package.pages
                    or not plugins.page_allowed(package, page, role, grants)):
                continue
            label = item.get("label")
            yield page, h(label[:100] if isinstance(label, str) and label.strip() else package.pages[page]), h(
                url_for("plugin_page", plugin_id=package.key, slug=page)
            )

    def render_tabs(items, active, label, extra_class=""):
        links = []
        for page, title, url in entries(items):
            selected = ' class="tab-link active" aria-current="page"' if page == active else ' class="tab-link"'
            links.append(f'<a href="{url}"{selected}>{title}</a>')
        return (f'<nav class="tabs-container plugin-tabs{extra_class}" aria-label="{label}">{"".join(links)}</nav>'
                if links else "")

    tab_html = render_tabs(result.get("tabs"), result.get("active_tab", slug), "Plugin sections")
    tab_html += render_tabs(result.get("subtabs"), slug, "Plugin subsections", " plugin-subtabs")
    picker = result.get("page_picker")
    if isinstance(picker, dict):
        choices = list(entries(picker.get("pages")))
        if choices:
            options = "".join(
                f'<option value="{url}"{" selected" if page == slug else ""}>{label}</option>'
                for page, label, url in choices
            )
            label = picker.get("label")
            label = h(label[:100] if isinstance(label, str) and label.strip() else "Page")
            return tab_html, (f'<label class="plugin-page-picker plugin-field">{label}'
                              f'<select data-plugin-page-picker>{options}</select></label>')
    return tab_html, ""


def handle_plugin_page(plugin_id, slug):
    user = current_user()
    if user:
        user = require_user()
        if not isinstance(user, dict):
            return user
        ctx = legacy_user_context(user)
        if demo_mode_enabled():
            return demo_mode_page("Plugins", ctx, "settings", "settings")
    else:
        if request.endpoint != "plugin_page" or not guest_receiver_enabled() or demo_mode_enabled():
            return redirect("/login")
        ctx = legacy_guest_context()
    package, state = plugins.load(plugin_id)
    if not package or slug not in package.pages:
        abort(404)
    grants = plugins.active_grants(package, state)
    if grants is None:
        abort(404)
    role = plugins.user_principals(user)[0] if user else "guest"
    user_grants = plugins.user_grants(user) if role in {"user", "receiver"} else set()
    if not plugins.page_allowed(package, slug, role, user_grants):
        abort(403)
    fields = {}
    if request.method == "POST":
        check_csrf()
        if request.form.get("plugin_digest") != package.digest:
            return redirect(request.path, code=303)
        multiple = {name for name in request.form.getlist("plugin_multiselect") if plugins.IDENTIFIER.fullmatch(name)}
        fields = {name[6:]: request.form[name][:4096] for name in request.form
                  if name.startswith("field_") and plugins.IDENTIFIER.fullmatch(name[6:])}
        if len(fields.keys() | multiple) > 16:
            abort(400)
        for name in multiple:
            values = request.form.getlist(f"field_{name}")
            if len(values) > 100:
                abort(400)
            fields[name] = [value[:255] for value in values]
        if request.form.get("plugin_message_editor") == "1":
            if role != "admin" or "broadcast_manage" not in grants:
                abort(403)
            from srv.web.plugin_message_form import submitted_message_fields

            fields = submitted_message_fields(request.form)
    title = package.pages[slug]
    status = 200
    refresh_script = ""
    summary = ""
    toolbar = ""
    tabs = ""
    page_style = SETTINGS_STYLE
    page_script = ""
    page_assets = ""
    message_layout = False
    try:
        permissions = sorted(
            permission for permission in package.user_permissions
            if role == "admin" or (package.key, package.digest, permission) in user_grants
        )
        result = plugins.run(package, grants, {
            "page": slug, "method": request.method, "fields": fields,
            "user": {"role": role, "permissions": permissions},
        }, administrator=role == "admin")
        summary = page_summary(result)
        toolbar = page_toolbar(result, package, role, user_grants)
        tabs, picker = page_navigation(result, package, slug, role, user_grants)
        content = page_content(result, package, role, user_grants)
        allow_assets = role == "admin" and "broadcast_manage" in grants
        action = result.get("action")
        message_layout = allow_assets and isinstance(action, dict) and action.get("layout") == "message"
        if message_layout:
            from srv.web.pages.messages.form_common import MARKDOWN_ASSETS, MESSAGE_FORM_SCRIPT, MESSAGE_FORM_STYLE

            page_style = SETTINGS_STYLE + MESSAGE_FORM_STYLE
            page_script = MESSAGE_FORM_SCRIPT
            page_assets = MARKDOWN_ASSETS
        content = picker + content + page_action(result, package, allow_assets=allow_assets)
        refresh = result.get("refresh_seconds")
        if request.method == "GET" and type(refresh) is int and 15 <= refresh <= 300:
            refresh_script = f"setTimeout(() => window.location.reload(), {refresh * 1000});"
    except Exception:
        current_app.logger.exception("Plugin page failed for %s", package.key)
        content = '<p role="alert">This plugin could not complete the request.</p>'
        status = 500
    assets = (f'{PLUGIN_STYLE}<link rel="stylesheet" href="/assets/page-overview.css">'
              '<script defer src="/assets/plugin-forms.js"></script>')
    card_class = "info-card plugin-page" if message_layout else "info-card login-settings plugin-page"
    card = f'<section class="{card_class}">{content}</section>' if content else ""
    body = (f'{assets}<header class="overview-header"><h1>{h(title)}</h1>{toolbar}</header>'
            f'{tabs}{summary}{card}')
    return legacy_page(title, ctx, f"plugin:{package.key}:{slug}", page_style, body, page_script + refresh_script, page_assets), status
