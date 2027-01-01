from srv.bell_feature import SETTING as BELLS
from srv.optional_features import CALL_RECORDING, WAKEUP_CALLS, feature_enabled, feature_override
from srv.web.app import (
    demo_mode_enabled, demo_mode_page, jsonify, legacy_user_context,
    redirect, request, require_admin, save_setting,
)
from srv.web.pages.admin.settings.common import settings_page
from srv.web.plugin_views import ACTION_ERRORS, WARNING_SCRIPT, management_action, management_html


FEATURES = (
    (BELLS, "FEATURE_BELLS", "1", "Bells", "bell"),
    (WAKEUP_CALLS, "FEATURE_WAKEUPCALL", "0", "Wake Up Calls", "bed"),
    (CALL_RECORDING, "FEATURE_CALLRECORDING", "0", "Call recording", "phone-volume"),
)


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    ctx = legacy_user_context(user)
    ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    plugin_error = ""
    if request.method == "POST":
        if demo_mode_enabled():
            if ajax:
                return jsonify(status="error", message="Demo Mode is enabled.")
            return demo_mode_page("Features", ctx, "settings", "settings")
        if "plugin_operation" in request.form:
            try:
                response = management_action()
                if response is not None:
                    return response
                return redirect("/admin/settings/features", code=303)
            except ACTION_ERRORS as exc:
                plugin_error = str(exc)
        else:
            for setting, environment, _, label, _ in FEATURES:
                if feature_override(environment) is None:
                    save_setting(setting, "1" if request.form.get(setting) else "0", f"Enable {label} (0/1)")
            return jsonify(status="success") if ajax else redirect("/admin/settings/features")

    config = ctx["settings"]
    feature_rows = []
    for setting, environment, default, label, icon in FEATURES:
        checked = " checked" if feature_enabled(config, setting, environment, default) else ""
        disabled = " disabled" if feature_override(environment) is not None else ""
        feature_rows.append(f"""
            <label class="info-row">
                <input type="checkbox" name="{setting}"{checked}{disabled}>
                <i class="fa-solid fa-{icon}" aria-hidden="true"></i>
                <span class="info-label">{label}</span>
            </label>""")
    body = f"""
    <style>
    .optional-features .info-row {{ justify-content:flex-start; gap:12px; border-bottom:0; cursor:pointer; }}
    .optional-features .info-row input {{ margin:0; accent-color:var(--ops-accent); }}
    .optional-features .info-row i {{ display:grid; place-items:center; width:1.75rem; height:1.75rem; border-radius:6px; background:var(--ops-accent-hover); color:#fff; }}
    .optional-features .info-row:has(input:disabled) {{ opacity:.6; cursor:default; }}
    .optional-features button {{ margin-top:12px; }}
    </style>
    <section class="plugin-management optional-features">
        <div class="plugin-management-head"><h2>Optional features</h2></div>
        <form id="optionalFeaturesForm" class="info-card login-settings" method="post">
            {"".join(feature_rows)}
            <button type="button" id="saveFeatures">Save Settings</button>
            <span class="save-status" id="featuresStatus" role="status"></span>
        </form>
    </section>"""
    script = """
    document.addEventListener('DOMContentLoaded', () => {
      postSettings('optionalFeaturesForm', 'saveFeatures', 'featuresStatus', 'Feature settings saved.', true);
    });
    """
    return settings_page(
        "Features", ctx, "features",
        body + management_html(plugin_error, review_plugin=request.args.get("review_plugin", "")),
        script + WARNING_SCRIPT,
    )
