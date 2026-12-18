from srv.web.app import *
from srv.web.account_email import settings_panel as email_settings_panel
from srv.web import passkeys
from srv.web.passkey_views import PASSKEY_DIALOG_STYLE, passkey_script, render_passkey_list
from srv import notification_preferences as notifications
from srv.email_delivery import broadcast_email_enabled, queue_account_security_email


NOTIFICATION_ROWS = (
    ("account", "Account notifications", "user"),
    ("low", "Low-priority broadcasts", "circle-down"),
    ("normal", "Normal-priority broadcasts", "bell"),
    ("high", "High-priority broadcasts", "circle-up"),
    ("emergency", "Emergency broadcasts", "triangle-exclamation"),
)
NOTIFICATION_CHANNELS = (
    ("desktop", "Desktop", "desktop"), ("mobile", "Mobile", "mobile-screen"), ("email", "Email", "envelope"),
)


def saved_notification_preferences(user_id):
    row = query_one("SELECT notification_preferences FROM users WHERE id=%s LIMIT 1", (user_id,)) or {}
    return notifications.preferences(row.get("notification_preferences"))


def notification_csrf_token():
    session_id = session.get("web_session_id")
    if not session_id:
        abort(403)
    return hmac.new(
        app.secret_key.encode(), f"user-settings:notifications:{session_id}".encode(), hashlib.sha256,
    ).hexdigest()


def notification_panel(user_id, email_enabled):
    prefs = saved_notification_preferences(user_id)
    csrf = notification_csrf_token()
    demo_form_attr = ' onsubmit="openDemoModePopup(\'user-settings\'); return false;"' if demo_mode_enabled() else ""
    headers = "".join(
        f'<th scope="col"><i class="fa-solid fa-{icon}" aria-hidden="true"></i> {label}</th>'
        for _, label, icon in NOTIFICATION_CHANNELS
    )
    rows = []
    for key, label, icon in NOTIFICATION_ROWS:
        cells = []
        for channel, channel_label, _ in NOTIFICATION_CHANNELS:
            unavailable = channel == "email" and not email_enabled
            checked = " checked" if not unavailable and prefs[key][channel] else ""
            disabled = " disabled" if unavailable or notifications.forced(key, channel) else ""
            cells.append(f'<td><input type="checkbox" name="{key}_{channel}" aria-label="{label} via {channel_label}"{checked}{disabled}></td>')
        rows.append(f'<tr><th scope="row"><i class="fa-solid fa-{icon}" aria-hidden="true"></i> {label}</th>{"".join(cells)}</tr>')
    return f"""
    <style>
    .notification-grid-wrap {{overflow-x:auto;margin-bottom:16px}}
    .notification-grid {{border-collapse:collapse;width:100%;font-size:.9rem}}
    .notification-grid th,.notification-grid td {{padding:10px 6px;border-bottom:1px solid #8884;text-align:center}}
    .notification-grid th[scope=row] {{text-align:left}}
    .notification-grid th i {{color:var(--ops-accent)}}
    .notification-grid input {{accent-color:var(--ops-accent);width:1.15rem;height:1.15rem}}
    .notification-grid input:disabled {{opacity:.6;accent-color:#888}}
    @media(max-width:520px){{.notification-grid th i{{display:block;margin-bottom:3px}}}}
    </style>
    <section class="card">
      <h2>Notifications</h2>
      <form method="post" action="/user/settings?tab=notifications"{demo_form_attr}>
        <input type="hidden" name="action" value="save_notifications">
        <input type="hidden" name="csrf" value="{h(csrf)}">
        <div class="notification-grid-wrap"><table class="notification-grid">
          <thead><tr><th scope="col">Notification</th>{headers}</tr></thead>
          <tbody>{"".join(rows)}</tbody>
        </table></div>
        <button class="btn-primary" type="submit">Save</button>
      </form>
    </section>"""


def session_agent_label(row):
    session_type = str((row or {}).get("session_type") or "web").strip().lower()
    agent = str((row or {}).get("user_agent") or "").strip()
    if session_type != "desktop":
        return agent or "Unknown"
    lowered = agent.lower()
    if "windows" in lowered:
        os_name = "Windows"
    elif "mac os" in lowered or "macos" in lowered or "macintosh" in lowered or "darwin" in lowered:
        os_name = "macOS"
    elif "linux" in lowered:
        os_name = "Linux"
    else:
        os_name = "Unknown OS"
    return f"Desktop Client - {os_name}"


USER_SETTINGS_STYLE = r"""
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
#mobile-header{ display:flex; background-color:var(--ops-accent-hover); color:#FFF; padding:calc(12px + env(safe-area-inset-top)) 16px 12px 16px; align-items:center; justify-content:space-between; position:fixed; top:0; left:0; right:0; z-index:1100; }
#mobile-header h2{ margin:0; font-size:1.1em; font-weight:400; color:#FFF; }
#mobile-header .hamburger{ font-size:1.5em; cursor:pointer; }
#overlay{ display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.3); z-index:900; }
#overlay.active{ display:block; }
#content{ margin-left:220px; padding:24px; min-height:100vh; width:calc(100% - 220px); box-sizing:border-box; transition:margin-left 0.3s ease; }
@media(max-width:767px){ #content{ margin-left:0; width:100%; padding-top:70px; } }
.page-header { display:flex; align-items:flex-end; justify-content:space-between; gap:16px; margin-bottom:18px; flex-wrap:wrap; }
.page-header h1 { margin:0; font-weight:400; }
.page-header p { margin:6px 0 0 0; color:#666; }
.card { background:#FFF; border:1px solid #EEE; border-radius:12px; box-shadow:0 2px 4px rgba(0,0,0,0.08); padding:18px; }
.card h2 { margin:0 0 14px 0; font-size:1.1em; font-weight:500; color:var(--ops-accent); }
.flash, .error { padding:12px; border-radius:10px; margin-bottom:16px; }
.flash.success { background:#E8F5E9; border:1px solid #A5D6A7; color:#1B5E20; }
.flash.error, .error { background:#FFEBEE; border:1px solid #EF9A9A; color:#B71C1C; }
.subtabs { display:flex; gap:10px; margin:0 0 18px 0; border-bottom:1px solid #EEE; flex-wrap:wrap; }
.subtab-link { padding:10px 16px; border:1px solid transparent; border-bottom:none; border-radius:6px 6px 0 0; background:#F5F5F5; color:#555; text-decoration:none; }
.subtab-link.active { background:var(--ops-accent); color:#FFF; border-color:var(--ops-accent); }
.field-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:14px; }
.field { display:flex; flex-direction:column; gap:6px; margin-bottom:14px; }
.field label { color:#555; font-size:0.9em; }
.field input,.field select { border:1px solid #CCC; border-radius:6px; padding:10px; font:inherit; box-sizing:border-box; background:#FFF; color:#202124; }
.style-form { max-width:560px; }
.style-form textarea { min-height:180px; resize:vertical; border:1px solid #CCC; border-radius:6px; padding:10px; font:inherit; box-sizing:border-box; background:#FFF; color:#202124; }
.custom-css-settings { margin-bottom:14px; border:1px solid #E0E0E0; border-radius:8px; overflow:hidden; }
.custom-css-settings summary { padding:10px; cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:12px; color:#555; font-size:.9em; list-style:none; }
.custom-css-settings summary::-webkit-details-marker { display:none; }
.custom-css-settings summary::after { content:'\25BE'; margin-left:auto; transition:transform .2s ease; }
.custom-css-settings[open] summary::after { transform:rotate(180deg); }
.custom-css-status { font-weight:700; margin-left:auto; }
.custom-css-body { padding:0 10px 10px; }
.custom-css-body textarea { width:100%; }
.custom-css-settings.disabled { background:#F5F5F5; color:#777; }
.custom-css-settings.disabled summary { color:#777; }
.custom-css-settings.disabled textarea { background:#E8E8E8; color:#777; cursor:not-allowed; }
.style-dropdown { position:relative; }
.style-dropdown-button { width:100%; min-height:42px; border:1px solid #CCC; border-radius:6px; padding:10px; font:inherit; background:#FFF; color:#202124; display:flex; align-items:center; justify-content:space-between; gap:10px; cursor:pointer; text-align:left; }
.style-dropdown-button:hover { background:#FFF; color:#202124; }
.style-dropdown-value,.style-dropdown-option { display:flex; align-items:center; gap:10px; }
.style-color-dot { width:12px; height:12px; border-radius:50%; background:var(--style-color); flex:0 0 12px; }
.style-dropdown-menu { display:none; position:absolute; top:calc(100% + 6px); left:0; right:0; z-index:20; border:1px solid #DADCE0; border-radius:10px; background:#FFF; box-shadow:0 8px 18px rgba(0,0,0,0.15); padding:6px; }
.style-dropdown.open .style-dropdown-menu { display:grid; }
.style-dropdown-option { width:100%; border:0; border-radius:6px; padding:10px; background:transparent; color:#202124; font:inherit; cursor:pointer; text-align:left; }
.style-dropdown-option:hover,.style-dropdown-option.selected { background:var(--ops-sidebar-hover); color:var(--ops-accent-hover); }
#styleSaveButton { background:var(--style-preview-accent,var(--ops-accent)); color:var(--style-preview-on-accent,var(--ops-on-accent)); }
#styleSaveButton:hover { background:var(--style-preview-accent-hover,var(--ops-accent-hover)); }
.form-actions { display:flex; align-items:center; gap:12px; margin-top:8px; flex-wrap:wrap; }
.btn-primary { background:var(--ops-accent); color:#FFF; border:none; border-radius:6px; padding:10px 14px; cursor:pointer; font:inherit; text-decoration:none; display:inline-flex; align-items:center; gap:8px; }
.btn-secondary { color:var(--ops-accent); text-decoration:none; padding:10px 12px; display:inline-flex; align-items:center; justify-content:center; background:#FFF; border:1px solid var(--ops-accent); border-radius:6px; cursor:pointer; font:inherit; }
.muted { color:#777; font-size:0.9em; }
.token-toolbar { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:14px; flex-wrap:wrap; }
.token-list { display:grid; gap:12px; }
.token-item { border:1px solid #E5E7EB; border-radius:12px; padding:14px; background:#FAFBFD; }
.token-head { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:8px; flex-wrap:wrap; }
.token-delete { border:0; background:transparent; color:#B71C1C; cursor:pointer; border-radius:50%; width:36px; height:36px; font-size:1em; }
.token-delete:hover { background:#FFEBEE; }
.token-name { font-weight:500; color:#202124; }
.token-meta { display:flex; flex-wrap:wrap; gap:12px; color:#666; font-size:0.9em; }
.token-create-form { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:14px; }
.token-modal-backdrop { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.55); z-index:2200; align-items:center; justify-content:center; padding:20px; box-sizing:border-box; }
.token-modal-backdrop.active { display:flex; }
.token-modal { width:min(520px, 100%); background:#FFF; border-radius:18px; box-shadow:0 24px 60px rgba(0,0,0,0.25); padding:22px; }
.token-modal h3 { margin:0 0 8px 0; font-weight:500; color:var(--ops-accent); }
.token-modal p { margin:0 0 16px 0; color:#666; }
.token-display { display:flex; align-items:center; gap:10px; margin:16px 0; }
.token-display input { flex:1; border:1px solid #CCC; border-radius:8px; padding:12px; font:inherit; background:#F8FAFC; }
.token-actions { display:flex; justify-content:flex-end; gap:10px; flex-wrap:wrap; margin-top:18px; }
.general-row { display:flex; align-items:center; justify-content:space-between; gap:16px; flex-wrap:wrap; }
.general-row h2 { margin-bottom:6px; }
.general-row p { margin:0; color:#666; }
.security-section + .security-section { border-top:1px solid var(--ops-border, #8885); margin-top:18px; padding-top:18px; }
.security-section h3 { margin:0 0 6px; font-size:1em; }
.security-section button[hidden] { display:none; }
#passkey-password-dialog {
    color-scheme:light; background:#fff; color:#202124; border:1px solid #dadce0;
    border-radius:28px; padding:24px;
}
#passkey-password-title {
    margin:0 0 18px; color:var(--ops-accent, #c8654c); font-size:20px; font-weight:500; line-height:1.4;
}
#passkey-password {
    box-sizing:border-box; width:100%; min-height:52px; padding:12px 16px;
    border:0; border-bottom:1px solid #80868b; border-radius:4px 4px 0 0;
    background:#f1f3f4; color:#202124; font:inherit;
}
#passkey-password:focus {
    outline:none; border-bottom-color:var(--ops-accent, #c8654c);
    box-shadow:inset 0 -1px var(--ops-accent, #c8654c);
}
#passkey-password-dialog .token-actions button {
    min-height:40px; padding:0 20px; border:0; border-radius:999px;
    font:inherit; font-weight:500; cursor:pointer;
}
#passkey-password-dialog .btn-secondary { background:transparent; color:#202124; }
#passkey-password-dialog .btn-secondary:hover { background:#2021240f; }
#passkey-password-dialog .btn-primary { color:var(--ops-on-accent, #fff); }
#passkey-password-dialog .btn-primary:hover { background:var(--ops-accent-hover, var(--ops-accent)); }
#passkey-password-dialog button:focus-visible { outline:2px solid var(--ops-accent, #c8654c); outline-offset:2px; }
#passkey-password-dialog button:disabled { opacity:.45; cursor:default; }
.low-data-switch { flex:none; }
.low-data-preference { flex-wrap:nowrap; padding-right:4px; }
.low-data-preference p { margin-top:4px; }
.low-data-switch input:checked + .slider { background-color:rgba(200,101,76,.28); }
.low-data-switch input:checked + .slider:before { background-color:#C8654C; }
.low-data-switch input:focus-visible + .slider { outline:2px solid #C8654C; outline-offset:4px; }
.session-table { border:1px solid #E0E0E0; border-radius:12px; background:#FFF; overflow:hidden; }
.session-head,.session-row { display:grid; grid-template-columns:minmax(120px,.8fr) minmax(120px,.85fr) minmax(130px,.8fr) minmax(260px,2fr) auto; gap:12px; align-items:start; padding:10px 14px; }
.session-head { background:#F8F9FA; color:#5F6368; font-size:0.78em; font-weight:600; letter-spacing:.03em; text-transform:uppercase; }
.session-row { border-top:1px solid #ECEFF1; }
.session-cell { min-width:0; color:#202124; line-height:1.32; overflow-wrap:anywhere; font-size:0.92em; }
.session-cell.muted { color:#5F6368; }
.session-primary { min-width:0; }
.session-title { font-weight:500; color:#202124; line-height:1.28; }
.session-subtitle { margin-top:2px; color:#5F6368; font-size:0.86em; line-height:1.34; white-space:pre-wrap; }
.session-actions { display:flex; gap:6px; justify-content:flex-end; flex-wrap:wrap; align-self:center; }
.session-badge { display:inline-flex; align-items:center; padding:4px 8px; border-radius:999px; background:#E3F2FD; color:var(--ops-accent-hover); font-size:0.78em; font-weight:500; }
.session-badge.current { background:#E8F5E9; color:#1B5E20; }
.session-footer { display:flex; justify-content:space-between; align-items:center; gap:12px; margin-top:12px; flex-wrap:wrap; }
.session-limit-form { display:flex; align-items:center; gap:8px; flex-wrap:wrap; color:#666; }
.session-limit-form select { border:1px solid #CCC; border-radius:6px; padding:8px 10px; font:inherit; background:#FFF; }
.session-empty { padding:22px; text-align:center; color:#777; }
.session-history-card { margin-top:18px; }
@media(max-width:767px){ .session-head{display:none;} .session-row{grid-template-columns:1fr;gap:10px;} .session-cell[data-label]::before,.session-actions[data-label]::before{content:attr(data-label);display:block;font-size:0.76em;font-weight:600;letter-spacing:.03em;text-transform:uppercase;color:#777;margin-bottom:4px;} .session-actions{justify-content:flex-start;} }
@media(min-width:768px){ #mobile-header{ display:none; } }
@media(prefers-color-scheme:dark){
body,html{ background-color:#121212; color:#E0E0E0; }
#sidebar{ background-color:#424242; }
#sidebar h2{ background-color:#303030; color:#FFF; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#E0E0E0; }
#sidebar a.active,#sidebar a:hover{ background-color:#505050; }
#mobile-header{ background-color:#424242; }
#content{ background-color:#121212; }
.card{ border:1px solid #333; background-color:#1E1E1E; }
.card h2 { color:var(--ops-accent); }
.page-header p,.field label,.muted,.token-meta,.token-modal p,.general-row p{ color:#BBB; }
.field input,.field select,.token-display input,.style-form textarea { background:#121212; border-color:#444; color:#E0E0E0; }
.style-dropdown-button { background:#121212; border-color:#444; color:#E0E0E0; }
.style-dropdown-button:hover { background:#121212; color:#E0E0E0; }
.style-dropdown-menu { background:#1E1E1E; border-color:#444; }
.style-dropdown-option { color:#E0E0E0; }
.style-dropdown-option:hover,.style-dropdown-option.selected { background:#2A2A2A; color:var(--ops-accent); }
.custom-css-settings { border-color:#444; }
.custom-css-settings summary { color:#BBB; }
.custom-css-settings.disabled { background:#252525; color:#888; }
.custom-css-settings.disabled summary { color:#999; }
.custom-css-settings.disabled textarea { background:#2A2A2A; color:#888; }
.btn-primary { background:var(--ops-accent); color:#FFF; }
.btn-secondary { color:var(--ops-accent); border-color:var(--ops-accent); background:#1E1E1E; }
.flash.success { background:#12301A; border-color:#2E7D32; color:#C8E6C9; }
.flash.error,.error { background:#3B1515; border-color:#6D2A2A; color:#FFCDD2; }
.subtabs { border-bottom-color:#333; }
.subtab-link { background:#2A2A2A; color:#BBB; }
.subtab-link.active { background:var(--ops-accent); color:#FFF; border-color:var(--ops-accent); }
.token-item { border-color:#333; background:#171A1F; }
.token-name { color:#EDEDED; }
.token-modal { background:#1E1E1E; }
.token-modal h3 { color:var(--ops-accent); }
#passkey-password-dialog {
    color-scheme:dark; background:color-mix(in srgb, #202124 92%, var(--ops-accent, #c8654c));
    color:#fff; border-color:#45464a;
}
#passkey-password-title { color:#fff; }
#passkey-password {
    background:#303134; color:#fff; border-bottom-color:#aaa;
}
#passkey-password:focus {
    border-bottom-color:#fff; box-shadow:inset 0 -1px #fff;
}
#passkey-password-dialog .btn-secondary { color:#fff; }
#passkey-password-dialog .btn-secondary:hover { background:#ffffff14; }
#passkey-password-dialog button:focus-visible { outline-color:#fff; }
.session-table { background:#1E1E1E; border-color:#333; }
.session-head { background:#202124; color:#BBB; }
.session-row { border-top-color:#333; background:#1E1E1E; }
.session-cell,.session-title { color:#EDEDED; }
.session-cell.muted,.session-subtitle,.session-limit-form,.session-empty { color:#BBB; }
.session-badge { background:rgba(200,101,76,.14); color:var(--ops-accent); }
.session-badge.current { background:#12301A; color:#C8E6C9; }
.session-limit-form select { background:#121212; border-color:#444; color:#E0E0E0; }
}
"""


def format_datetime(value):
    if not value or str(value) in {"0000-00-00 00:00:00", "None"}:
        return "Never"
    if hasattr(value, "strftime"):
        return locale_datetime_text(value, seconds=False)
    return str(value)


def passkeys_section(user, can_add):
    listing = render_passkey_list(
        user["id"], format_datetime,
        delete_url="/user/settings/passkeys" if can_add else "",
        return_url="/user/settings?tab=general#passkeys",
    )
    add_control = ""
    add_form = ""
    if can_add:
        add_control = (
            '<button type="button" class="btn-primary" id="add-passkey" aria-haspopup="dialog" '
            'aria-controls="passkey-password-dialog" hidden><i class="fa-solid fa-plus" aria-hidden="true"></i> Add Passkey</button>'
        )
        add_form = """
        <p id="passkey-browser-unavailable" class="muted" hidden>Passkeys are not supported on this client</p>
        <dialog id="passkey-password-dialog" class="token-modal passkey-dialog" role="dialog" aria-modal="true" aria-labelledby="passkey-password-title">
            <h3 id="passkey-password-title">To continue, please confirm your password</h3>
            <form action="/user/settings/passkeys" method="post">
                <input id="passkey-password" name="password" type="password" autocomplete="current-password"
                       aria-label="Current password" required autofocus>
                <div class="token-actions">
                    <button class="btn-secondary" type="button">Cancel</button>
                    <button class="btn-primary" type="submit">Continue</button>
                </div>
                <div class="error" role="status"></div>
            </form>
        </dialog>
        <dialog id="add-passkey-dialog" class="token-modal passkey-dialog" role="dialog" aria-modal="true" aria-labelledby="add-passkey-title">
            <h3 id="add-passkey-title">Add a passkey</h3>
            <form action="/user/settings/passkeys" method="post">
                <div class="field">
                    <label for="passkey-label">Passkey name (optional)</label>
                    <input id="passkey-label" name="label" maxlength="80" placeholder="Passkey" autofocus>
                </div>
                <div class="token-actions">
                    <button class="btn-secondary" type="button">Cancel</button>
                    <button class="btn-primary" type="submit">Create Passkey</button>
                </div>
                <div class="error" role="status"></div>
            </form>
        </dialog>"""
    return f"""
    <section class="security-section" id="passkeys" aria-labelledby="passkeys-heading">
        <div class="general-row">
            <h3 id="passkeys-heading">Passkeys</h3>
            {add_control}
        </div>
        {listing}
        {add_form}
        {passkey_script() if can_add else ""}
    </section>"""


def valid_datetime_local_string(value):
    if value == "":
        return True
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M")
        return True
    except ValueError:
        return False


def hash_password_value(password):
    salt = secrets.token_hex(16)
    return hashlib.sha256((password + salt).encode()).hexdigest(), salt


def fetch_api_tokens(user_id):
    ensure_api_token_schema()
    return query_all(
        """
        SELECT id, token_label, expires_at, created_at, last_used_at
        FROM api_tokens
        WHERE user_id=%s
        ORDER BY created_at DESC, id DESC
        """,
        (user_id,),
    )


def session_history_limit_value(raw_value):
    value = str(raw_value or "").strip().lower()
    if value == "all":
        return "all"
    try:
        number = int(value or "50")
    except ValueError:
        return 50
    return number if number in {50, 100, 250, 500} else 50


def session_limit_option_html(current, value, label):
    selected = str(current) == str(value)
    return f'<option value="{h(value)}"{" selected" if selected else ""}>{h(label)}</option>'


def handle_request():
    user = require_user()
    if not isinstance(user, dict):
        return user
    ctx = legacy_user_context(user)
    auth_provider = str((user or {}).get("auth_provider") or "local").strip().lower()
    synced_user = auth_provider in {"ldap", "oidc", "saml"}
    ldap_config = identity_provider_settings(ctx["settings"])
    ldap_writable = auth_provider == "ldap" and ldap_can_change_password(ldap_config)
    synced_password_change_url = identity_password_change_url(user, ctx["settings"])
    forced_password_change = user_requires_password_change(user)
    api_enabled = (
        str(ctx["settings"].get("api_http_enable", "0")) == "1"
        or str(ctx["settings"].get("api_https_enable", "0")) == "1"
    ) and not forced_password_change
    requested_tab = str(request.args.get("tab") or "").strip()
    history_limit = session_history_limit_value(request.args.get("limit"))
    open_password_modal = str(request.args.get("open") or "").strip().lower() == "password" or forced_password_change
    active_tab = requested_tab if requested_tab in {"general", "api-keys", "sessions", "notifications"} else "general"
    if active_tab == "notifications" and forced_password_change:
        active_tab = "general"
    if active_tab == "api-keys" and not api_enabled:
        active_tab = "general"
    stored_flash = session.pop("user_settings_flash", "")
    flash = f'<div class="flash success">{h(stored_flash)}</div>' if stored_flash else ""
    error_html = ""
    new_api_token = session.pop("user_settings_new_api_token", {})

    if request.method == "POST":
        action = str(request.form.get("action") or "").strip()
        if demo_mode_enabled():
            current_logout = (
                action == "logout_current_session"
                and request.form.get("session_id") == session.get("web_session_id")
            )
            if action != "save_low_data_mode" and not current_logout:
                return demo_mode_iframe_html("user-settings"), 403
        if action == "save_notifications":
            supplied_token = request.form.get("csrf", "")
            if forced_password_change or not hmac.compare_digest(
                notification_csrf_token().encode(), supplied_token.encode(),
            ):
                abort(403)
            values = {row: {channel: f"{row}_{channel}" in request.form for channel in notifications.CHANNELS}
                      for row in notifications.ROWS}
            if not broadcast_email_enabled(ctx["settings"]):
                saved = saved_notification_preferences(user["id"])
                for row in notifications.ROWS:
                    values[row]["email"] = saved[row]["email"]
            execute("UPDATE users SET notification_preferences=%s WHERE id=%s",
                    (json.dumps(notifications.preferences(values)), user["id"]))
            session["user_settings_flash"] = "Notification preferences updated."
            return redirect("/user/settings?tab=notifications", code=303)
        if action == "save_low_data_mode":
            response = redirect("/user/settings", code=303)
            cookie_options = {"secure": request.is_secure, "httponly": True, "samesite": "Lax"}
            if request.form.get("low_data_mode") == "1":
                response.set_cookie(LOW_DATA_COOKIE, "1", max_age=400 * 86400, **cookie_options)
            else:
                response.delete_cookie(LOW_DATA_COOKIE, **cookie_options)
            return response
        active_tab = str(request.form.get("tab") or active_tab).strip()
        if active_tab not in {"general", "api-keys", "sessions"}:
            active_tab = "general"
        if active_tab == "api-keys" and not api_enabled:
            active_tab = "general"
        if active_tab == "sessions":
            history_limit = session_history_limit_value(request.form.get("limit") or history_limit)
        if action == "save_style":
            theme = str(request.form.get("theme") or "system").strip().lower()
            accent_color = str(request.form.get("accent_color") or "orange").strip().lower()
            custom_css_allowed = str(ctx["settings"].get("allow_user_custom_css", "0")) == "1"
            custom_css = str(request.form.get("CSS") or "")
            font_allowed = ctx["settings"].get("allow_user_ui_font") == "1"
            ui_font = request.form.get("ui_font", user.get("ui_font") or "roboto")
            valid_accents = set(ACCENT_COLORS)
            if theme not in {"system", "light", "dark"} or accent_color not in valid_accents:
                error_html = '<div class="error">Select a valid theme and accent color.</div>'
            elif font_allowed and ui_font not in {"roboto", "tahoma"}:
                error_html = '<div class="error">Select a valid UI font.</div>'
            else:
                assignments = ["theme=%s", "accent_color=%s"]
                values = [theme, accent_color]
                if custom_css_allowed:
                    assignments.append("`CSS`=%s")
                    values.append(custom_css)
                if font_allowed:
                    assignments.append("ui_font=%s")
                    values.append(ui_font)
                execute(f"UPDATE users SET {', '.join(assignments)} WHERE id=%s", (*values, user.get("id")))
                remember_accent_cookie(accent_color)
                session["user_settings_flash"] = "Style updated."
                return redirect("/user/settings?tab=general")
        elif action == "change_password":
            if ldap_writable:
                limited = check_rate_limit("ldap-password", client_ip(), 5, 60)
                if limited:
                    return limited
                current = request.form.get("current_password", "")
                new = request.form.get("new_password", "")
                try:
                    if not current or not new or new != request.form.get("confirm_password"):
                        raise IdentityAccessDenied("Enter your current password and matching new passwords.")
                    change_ldap_password(user.get("external_id"), current, new, ldap_config)
                except IdentityAccessDenied as exc:
                    error_html = f'<div class="error">{h(exc)}</div>'
                    open_password_modal = True
                except Exception:
                    error_html = '<div class="error">The directory could not update your password.</div>'
                    open_password_modal = True
                else:
                    return redirect((take_login_redirect() if forced_password_change else "") or "/user/settings")
            elif synced_user:
                error_html = '<div class="error">To change your password, go through your Single Sign-On provider. Contact your system administrator for more information.</div>'
                active_tab = "general"
                open_password_modal = False
            else:
                current_password = str(request.form.get("current_password") or "")
                new_password = str(request.form.get("new_password") or "")
                confirm_password = str(request.form.get("confirm_password") or "")
                row = query_one("SELECT password, salt FROM users WHERE id=%s LIMIT 1", (user.get("id"),)) or {}
                current_hash = hashlib.sha256((current_password + str(row.get("salt") or "")).encode()).hexdigest()
                if not current_password or not new_password:
                    error_html = '<div class="error">Current password and new password are required.</div>'
                    open_password_modal = True
                elif current_hash != str(row.get("password") or ""):
                    error_html = '<div class="error">Current password is incorrect.</div>'
                    open_password_modal = True
                elif new_password != confirm_password:
                    error_html = '<div class="error">Password confirmation does not match.</div>'
                    open_password_modal = True
                else:
                    password_hash, salt = hash_password_value(new_password)
                    execute(
                        "UPDATE users SET password=%s, salt=%s, password_changed_at=NOW(), require_password_change=0 WHERE id=%s",
                        (password_hash, salt, user["id"]),
                    )
                    queue_account_security_email(user, "password_changed")
                    return_path = take_login_redirect() if forced_password_change else ""
                    if return_path:
                        session["user_settings_flash"] = "Password updated."
                        return redirect(return_path)
                    flash = '<div class="flash success">Password updated.</div>'
                    active_tab = "general"
                    open_password_modal = False
        elif action == "create_api_token" and api_enabled:
            active_tab = "api-keys"
            token_label = str(request.form.get("api_token_label") or "").strip()[:API_TOKEN_LABEL_LENGTH]
            expires_at = str(request.form.get("api_token_expires_at") or "").strip()
            if not valid_datetime_local_string(expires_at):
                error_html = '<div class="error">API key expiration must use the local date and time picker format.</div>'
            else:
                try:
                    token_value = create_api_token_value()
                    expires_value = None
                    if expires_at:
                        expires_value = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:%S")
                    execute(
                        "INSERT INTO api_tokens (user_id, token_hash, token_label, expires_at) VALUES (%s,%s,%s,%s)",
                        (user.get("id"), hash_api_token_value(token_value), token_label or None, expires_value),
                    )
                    session["user_settings_new_api_token"] = {"value": token_value, "label": token_label}
                    return redirect("/user/settings?tab=api-keys")
                except RuntimeError as exc:
                    error_html = f'<div class="error">{h(str(exc))}</div>'
        elif action == "delete_api_token" and api_enabled:
            active_tab = "api-keys"
            try:
                token_id = int(str(request.form.get("api_token_id") or ""))
            except ValueError:
                token_id = 0
            if token_id <= 0:
                error_html = '<div class="error">API key not found.</div>'
            else:
                execute("DELETE FROM api_tokens WHERE id=%s AND user_id=%s", (token_id, user.get("id")))
                session["user_settings_flash"] = "API key deleted."
                return redirect("/user/settings?tab=api-keys")
        elif action in {"revoke_session", "logout_current_session"}:
            active_tab = "sessions"
            target_session_id = str(request.form.get("session_id") or "").strip()
            current_session_id = str(session.get("web_session_id") or "").strip()
            if not target_session_id:
                error_html = '<div class="error">Session not found.</div>'
            elif not active_user_session_record(target_session_id, user.get("id")):
                error_html = '<div class="error">Session not found.</div>'
            else:
                revoke_user_session_record(target_session_id, user.get("id"))
                if action == "logout_current_session" or target_session_id == current_session_id:
                    session.clear()
                    return redirect("/index")
                flash = '<div class="flash success">Session ended.</div>'

    tabs = ['<a class="subtab-link' + (" active" if active_tab == "general" else "") + '" href="/user/settings?tab=general">General</a>']
    if not forced_password_change:
        tabs.append('<a class="subtab-link' + (" active" if active_tab == "notifications" else "") + '" href="/user/settings?tab=notifications">Notifications</a>')
    tabs.append('<a class="subtab-link' + (" active" if active_tab == "sessions" else "") + '" href="/user/settings?tab=sessions">Sessions</a>')
    if api_enabled:
        tabs.append('<a class="subtab-link' + (" active" if active_tab == "api-keys" else "") + '" href="/user/settings?tab=api-keys">API Keys</a>')
    tabs_html = '<div class="subtabs">' + "".join(tabs) + "</div>"
    demo_form_attr = ' onsubmit="openDemoModePopup(\'user-settings\'); return false;"' if demo_mode_enabled() else ""

    password_modal = ""
    if synced_user and not ldap_writable:
        password_body = (
            f'<a class="btn-primary" href="{h(synced_password_change_url)}" target="_blank" rel="noopener noreferrer"><i class="fa-solid fa-arrow-up-right-from-square"></i> Change Password</a>'
            if synced_password_change_url
            else '<p class="muted">To change your password, go through your Single Sign-On provider. Contact your system administrator for more information.</p>'
        )
    else:
        password_body = '<button class="btn-primary" type="button" onclick="openPasswordModal()"><i class="fa-solid fa-key" aria-hidden="true"></i> Change Password</button>'
        password_modal = f"""
    <div id="passwordModal" class="token-modal-backdrop{' active' if open_password_modal else ''}">
        <div class="token-modal">
            <h3>Change Password</h3>
            <form method="POST" action="/user/settings"{demo_form_attr}>
                <input type="hidden" name="action" value="change_password">
                <input type="hidden" name="tab" value="general">
                <div class="field">
                    <label for="current_password">Enter current password</label>
                    <input id="current_password" name="current_password" type="password" required>
                </div>
                <div class="field">
                    <label for="new_password">Enter new password</label>
                    <input id="new_password" name="new_password" type="password" required>
                </div>
                <div class="field">
                    <label for="confirm_password">Confirm new password</label>
                    <input id="confirm_password" name="confirm_password" type="password" required>
                </div>
                <div class="token-actions">
                    <button class="btn-secondary" type="button" onclick="closePasswordModal()">Close</button>
                    <button class="btn-primary" type="submit">Update Password</button>
                </div>
            </form>
        </div>
    </div>"""

    general_panel = ""
    if active_tab == "general":
        password_record = query_one("SELECT password_changed_at FROM users WHERE id=%s", (user["id"],)) or {}
        changed_at = password_record.get("password_changed_at")
        passkeys_html = ""
        if passkeys.AVAILABLE and passkeys.local_account(user) and not forced_password_change:
            passkeys_html = passkeys_section(user, not demo_mode_enabled())
        general_panel = f"""
    <div class="card">
        <h2>Security</h2>
        <section class="security-section" aria-labelledby="password-heading">
            <div class="general-row">
                <div>
                    <h3 id="password-heading">Password</h3>
                    <p>Last password change · {h(format_datetime(changed_at) if changed_at else "Unknown")}</p>
                </div>
                {password_body}
            </div>
        </section>
        {passkeys_html}
    </div>
    {password_modal}"""

    if active_tab == "general" and not forced_password_change:
        general_panel += email_settings_panel(user, ctx["settings"])

    theme_value = str(user.get("theme") or "system").strip().lower()
    if theme_value not in {"system", "light", "dark"}:
        theme_value = "system"
    accent_value = str(user.get("accent_color") or "orange").strip().lower()
    custom_css = str(user.get("CSS") or "")
    custom_css_allowed = str(ctx["settings"].get("allow_user_custom_css", "0")) == "1"
    accent_choices = (
        ("orange", "Open Paging Orange (Default)", "#C8654C"),
        ("blue", "Private-equity Blue", "#1976D2"),
        ("blue-green", "Calm Blue-Green", "#00897B"),
        ("green", "Go Green", "#388E3C"),
        ("yellow", "Warning Yellow", "#F9A825"),
        ("red", "Fire Red", "#D32F2F"),
        ("red-violet", "Red-Violet", "#C2185B"),
        ("violet", "Violet", "#7B1FA2"),
        ("blue-violet", "Blue-Violet", "#5E35B1"),
    )
    if accent_value not in {choice[0] for choice in accent_choices}:
        accent_value = "orange"
    selected_accent = next(choice for choice in accent_choices if choice[0] == accent_value)
    theme_options = "".join(
        f'<option value="{value}"{" selected" if value == theme_value else ""}>{label}</option>'
        for value, label in (("system", "System"), ("light", "Light"), ("dark", "Dark"))
    )
    accent_options = "".join(
        f'<button class="style-dropdown-option{" selected" if value == accent_value else ""}" type="button" data-value="{h(value)}" data-label="{h(label)}" data-color="{color}" data-hover="{ACCENT_COLORS[value][1]}" data-on-accent="{ACCENT_COLORS[value][2]}" onclick="selectAccent(this)"><span class="style-color-dot" style="--style-color:{color}"></span><span>{h(label)}</span></button>'
        for value, label, color in accent_choices
    )
    custom_css_section = ""
    if custom_css_allowed or custom_css:
        custom_css_disabled = not custom_css_allowed
        custom_css_section = f"""
            <details class="custom-css-settings{' disabled' if custom_css_disabled else ''}"{' open' if custom_css else ''}>
                <summary><span>Custom CSS</span>{'<strong class="custom-css-status">Disabled by system administrator</strong>' if custom_css_disabled else ''}</summary>
                <div class="custom-css-body">
                    <textarea id="custom_css" name="CSS"{' disabled' if custom_css_disabled else ''}>{h(custom_css)}</textarea>
                </div>
            </details>"""
    font_field = ""
    if ctx["settings"].get("allow_user_ui_font") == "1":
        tahoma = user.get("ui_font") == "tahoma"
        font_field = f"""
            <div class="field">
                <label for="ui_font">UI font</label>
                <select id="ui_font" name="ui_font">
                    <option value="roboto"{" selected" if not tahoma else ""}>Roboto</option>
                    <option value="tahoma"{" selected" if tahoma else ""}>Tahoma</option>
                </select>
            </div>"""
    general_panel += f"""
    <div class="card">
        <h2>Style</h2>
        <form class="style-form" method="POST" action="/user/settings"{demo_form_attr}>
            <input type="hidden" name="action" value="save_style">
            <input type="hidden" name="tab" value="general">
            <div class="field">
                <label for="theme">Theme</label>
                <select id="theme" name="theme">{theme_options}</select>
            </div>
            {font_field}
            <div class="field">
                <label for="accent_color_button">Accent Color</label>
                <input id="accent_color" name="accent_color" type="hidden" value="{h(accent_value)}">
                <div class="style-dropdown" id="accentColorDropdown">
                    <button class="style-dropdown-button" id="accent_color_button" type="button" aria-haspopup="listbox" aria-expanded="false" onclick="toggleAccentDropdown()">
                        <span class="style-dropdown-value"><span class="style-color-dot" style="--style-color:{selected_accent[2]}"></span><span>{h(selected_accent[1])}</span></span>
                        <i class="fa-solid fa-chevron-down"></i>
                    </button>
                    <div class="style-dropdown-menu" role="listbox">{accent_options}</div>
                </div>
            </div>
            {custom_css_section}
            <div class="form-actions">
                <button class="btn-primary" id="styleSaveButton" type="submit"><i class="fa-solid fa-save"></i> Save</button>
            </div>
        </form>
    </div>"""

    general_panel += f"""
    <div class="card">
        <h2>Preferences</h2>
        <form class="general-row low-data-preference" method="POST" action="/user/settings">
            <input type="hidden" name="action" value="save_low_data_mode">
            <div>
                <label id="low-data-label" for="low-data-mode">Low-data mode</label>
                <p id="low-data-description">When enabled, media will not be automatically downloaded to save bandwidth. This setting only applies per device. Audio from broadcasts will still automatically play if your device supports it.</p>
            </div>
            <label class="switch low-data-switch">
                <input type="checkbox" role="switch" id="low-data-mode" name="low_data_mode" value="1" aria-labelledby="low-data-label" aria-describedby="low-data-description" onchange="this.form.submit()"{' checked' if low_data_mode_enabled() else ''}>
                <span class="slider"></span>
            </label>
        </form>
    </div>"""

    api_panel = ""
    if api_enabled:
        token_rows = fetch_api_tokens(user.get("id"))
        delete_token_form_attr = demo_form_attr or ' onsubmit="return confirm(\'Delete this API key? This action cannot be undone.\');"'
        token_items = "".join(
            f"""<div class="token-item">
                <div class="token-head">
                    <div>
                        <div class="token-name">{h(row.get("token_label") or "Untitled key")}</div>
                    </div>
                    <form method="POST" action="/user/settings"{delete_token_form_attr}>
                        <input type="hidden" name="action" value="delete_api_token">
                        <input type="hidden" name="tab" value="api-keys">
                        <input type="hidden" name="api_token_id" value="{h(row.get('id'))}">
                        <button class="token-delete" type="submit" title="Delete API key" aria-label="Delete API key"><i class="fa-solid fa-trash"></i></button>
                    </form>
                </div>
                <div class="token-meta">
                    <span>Created: {h(format_datetime(row.get("created_at")))}</span>
                    <span>Last used: {h(format_datetime(row.get("last_used_at")))}</span>
                    <span>Expires: {h(format_datetime(row.get("expires_at")))}</span>
                </div>
            </div>"""
            for row in token_rows
        ) or '<div class="muted">No API keys yet.</div>'
        create_modal = f"""
    <div id="apiKeyCreateModal" class="token-modal-backdrop">
        <div class="token-modal">
            <h3>Create API Key</h3>
            <form method="POST" action="/user/settings"{demo_form_attr}>
                <input type="hidden" name="action" value="create_api_token">
                <input type="hidden" name="tab" value="api-keys">
                <div class="token-create-form">
                    <div class="field">
                        <label for="api_token_label">Label</label>
                        <input id="api_token_label" name="api_token_label" type="text" maxlength="{API_TOKEN_LABEL_LENGTH}" placeholder="Optional">
                    </div>
                    <div class="field">
                        <label for="api_token_expires_at">Expiration</label>
                        <input id="api_token_expires_at" name="api_token_expires_at" type="datetime-local">
                    </div>
                </div>
                <div class="token-actions">
                    <button class="btn-secondary" type="button" onclick="closeApiKeyCreateModal()">Close</button>
                    <button class="btn-primary" type="submit"><i class="fa-solid fa-key"></i> Create</button>
                </div>
            </form>
        </div>
    </div>"""
        reveal_modal = ""
        if isinstance(new_api_token, dict) and new_api_token.get("value"):
            reveal_modal = f"""
    <div id="apiKeyRevealModal" class="token-modal-backdrop active">
        <div class="token-modal">
            <h3>API Key Created</h3>
            <p>You will not be able to retrieve this key again.</p>
            <div class="token-display">
                <input id="new-api-key-value" type="password" value="{h(new_api_token.get("value"))}" readonly>
                <button class="btn-secondary" type="button" onclick="toggleNewApiKeyVisibility()">View</button>
            </div>
            <div class="token-actions">
                <button class="btn-primary" type="button" onclick="copyNewApiKey()">Copy</button>
                <button class="btn-secondary" type="button" onclick="closeApiKeyRevealModal()">Close</button>
            </div>
        </div>
    </div>"""
        api_panel = f"""
    <div class="card">
        <h2>API Keys</h2>
        <div class="token-toolbar">
            <button class="btn-primary" type="button" onclick="openApiKeyCreateModal()"><i class="fa-solid fa-plus"></i> Create</button>
        </div>
        <div class="token-list">{token_items}</div>
    </div>
    {create_modal}
    {reveal_modal}"""

    active_sessions = fetch_active_user_sessions(user.get("id"))
    current_session_id = str(session.get("web_session_id") or "").strip()
    history_rows = fetch_login_history_rows(user.get("id"), history_limit)
    history_total = login_history_total(user.get("id"))
    demo_sessions_banner = ""
    if demo_mode_enabled():
        now = datetime.now()
        current_rows = [row for row in active_sessions if str(row.get("session_id") or "").strip() == current_session_id]
        mock_active = [
            {
                "session_id": "demo-session-chrome-windows",
                "session_type": "web",
                "auth_provider": "local",
                "ip": "203.0.113.42",
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "created_at": now - timedelta(hours=3, minutes=12),
            },
            {
                "session_id": "demo-session-safari-iphone",
                "session_type": "web",
                "auth_provider": "local",
                "ip": "198.51.100.17",
                "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
                "created_at": now - timedelta(days=1, hours=2),
            },
            {
                "session_id": "demo-session-desktop-client",
                "session_type": "desktop",
                "auth_provider": "local",
                "ip": "192.0.2.88",
                "user_agent": "OpenPagingServer Desktop Client/1.0 (Windows NT 10.0; Win64; x64)",
                "created_at": now - timedelta(days=2, hours=6),
            },
        ]
        active_sessions = current_rows + mock_active
        history_rows = [
            {
                "auth_provider": "local",
                "session_type": "web",
                "login_time": now - timedelta(hours=3, minutes=12),
                "ip": "203.0.113.42",
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "session_id": "demo-session-chrome-windows",
            },
            {
                "auth_provider": "local",
                "session_type": "web",
                "login_time": now - timedelta(days=1, hours=2),
                "ip": "198.51.100.17",
                "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
                "session_id": "demo-session-safari-iphone",
            },
            {
                "auth_provider": "local",
                "session_type": "desktop",
                "login_time": now - timedelta(days=2, hours=6),
                "ip": "192.0.2.88",
                "user_agent": "OpenPagingServer Desktop Client/1.0 (Windows NT 10.0; Win64; x64)",
                "session_id": "demo-session-desktop-client",
            },
            {
                "auth_provider": "local",
                "session_type": "web",
                "login_time": now - timedelta(days=4, hours=9),
                "ip": "203.0.113.105",
                "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0",
                "session_id": "demo-session-firefox-linux",
            },
            {
                "auth_provider": "local",
                "session_type": "web",
                "login_time": now - timedelta(days=6, hours=1),
                "ip": "198.51.100.203",
                "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0",
                "session_id": "demo-session-edge-mac",
            },
        ]
        history_total = len(history_rows)
        demo_sessions_banner = '<div style="background:var(--ops-accent);color:#FFF;padding:12px 16px;border-radius:8px;margin-bottom:16px;font-size:0.95em;"><i class="fa-solid fa-circle-info" style="margin-right:8px;"></i>Fictional content is shown here because demo mode is active</div>'
    history_shown = len(history_rows)
    active_session_rows = ""
    if active_sessions:
        rendered_rows = []
        for row in active_sessions:
            row_session_id = str(row.get("session_id") or "").strip()
            is_current = row_session_id == current_session_id
            action_label = "Logout" if is_current else "End Session"
            action_name = "logout_current_session" if is_current else "revoke_session"
            badge = '<span class="session-badge current">Current Session</span>' if is_current else '<span class="session-badge">Active</span>'
            rendered_rows.append(
                f"""<div class="session-row">
                    <div class="session-primary">
                        <div class="session-title">{badge}</div>
                        <div class="session-subtitle">{h(str(row.get("auth_provider") or "local").upper())} / {h(str(row.get("session_type") or "web").capitalize())}</div>
                    </div>
                    <div class="session-cell" data-label="Logged In">{h(format_datetime(row.get("created_at")))}</div>
                    <div class="session-cell" data-label="IP Address">{h(row.get("ip") or "Unknown")}</div>
                    <div class="session-cell" data-label="Client">{h(session_agent_label(row))}</div>
                    <div class="session-actions" data-label="Actions">
                        <form method="POST" action="/user/settings"{demo_form_attr if not is_current else ""}>
                            <input type="hidden" name="action" value="{action_name}">
                            <input type="hidden" name="tab" value="sessions">
                            <input type="hidden" name="limit" value="{h(history_limit)}">
                            <input type="hidden" name="session_id" value="{h(row_session_id)}">
                            <button class="btn-secondary" type="submit">{action_label}</button>
                        </form>
                    </div>
                </div>"""
            )
        active_session_rows = f"""<div class="session-table">
            <div class="session-head">
                <div>Status</div>
                <div>Logged In</div>
                <div>IP Address</div>
                <div>Client</div>
                <div>Actions</div>
            </div>
            {''.join(rendered_rows)}
        </div>"""
    else:
        active_session_rows = '<div class="session-empty">No active sessions found.</div>'

    history_render_rows = ""
    if history_rows:
        rendered_rows = []
        for row in history_rows:
            rendered_rows.append(
                f"""<div class="session-row">
                    <div class="session-primary">
                        <div class="session-title">{h(str(row.get("auth_provider") or "local").upper())}</div>
                        <div class="session-subtitle">{h(str(row.get("session_type") or "web").capitalize())}</div>
                    </div>
                    <div class="session-cell" data-label="Logged In">{h(format_datetime(row.get("login_time")))}</div>
                    <div class="session-cell" data-label="IP Address">{h(row.get("ip") or "Unknown")}</div>
                    <div class="session-cell" data-label="Client">{h(session_agent_label(row))}</div>
                    <div class="session-cell muted" data-label="Session">{h(str(row.get("session_id") or "")[:18] + ('...' if len(str(row.get('session_id') or '')) > 18 else '')) or 'N/A'}</div>
                </div>"""
            )
        history_render_rows = f"""<div class="session-table">
            <div class="session-head">
                <div>Provider</div>
                <div>Logged In</div>
                <div>IP Address</div>
                <div>Client</div>
                <div>Session</div>
            </div>
            {''.join(rendered_rows)}
        </div>"""
    else:
        history_render_rows = '<div class="session-empty">No login history yet.</div>'

    limit_options = "".join(
        session_limit_option_html(history_limit, value, label)
        for value, label in (("50", "50"), ("100", "100"), ("250", "250"), ("500", "500"), ("all", "All"))
    )
    sessions_panel = f"""
    {demo_sessions_banner}
    <div class="card">
        <h2>Current Sessions</h2>
        {active_session_rows}
    </div>
    <div class="card session-history-card">
        <h2>Login History</h2>
        {history_render_rows}
        <div class="session-footer">
            <div class="muted">Showing {h(history_shown)} of {h(history_total)}</div>
            <form method="GET" action="/user/settings" class="session-limit-form">
                <input type="hidden" name="tab" value="sessions">
                <label for="session_history_limit">Showing</label>
                <select id="session_history_limit" name="limit" onchange="this.form.submit()">
                    {limit_options}
                </select>
                <span>of {h(history_total)}</span>
            </form>
        </div>
    </div>"""

    script = """
<script>
function openPasswordModal() {
  const modal = document.getElementById('passwordModal');
  if (modal) modal.classList.add('active');
}
function closePasswordModal() {
  const modal = document.getElementById('passwordModal');
  if (modal) modal.classList.remove('active');
}
function openApiKeyCreateModal() {
  const modal = document.getElementById('apiKeyCreateModal');
  if (modal) modal.classList.add('active');
}
function closeApiKeyCreateModal() {
  const modal = document.getElementById('apiKeyCreateModal');
  if (modal) modal.classList.remove('active');
}
function closeApiKeyRevealModal() {
  const modal = document.getElementById('apiKeyRevealModal');
  if (modal) modal.classList.remove('active');
}
function toggleAccentDropdown() {
  const dropdown = document.getElementById('accentColorDropdown');
  const button = document.getElementById('accent_color_button');
  if (!dropdown || !button) return;
  const open = dropdown.classList.toggle('open');
  button.setAttribute('aria-expanded', open ? 'true' : 'false');
}
function selectAccent(option) {
  const dropdown = document.getElementById('accentColorDropdown');
  const button = document.getElementById('accent_color_button');
  const input = document.getElementById('accent_color');
  if (!dropdown || !button || !input || !option) return;
  input.value = option.dataset.value;
  button.querySelector('.style-dropdown-value').innerHTML = '<span class="style-color-dot" style="--style-color:' + option.dataset.color + '"></span><span></span>';
  button.querySelector('.style-dropdown-value span:last-child').textContent = option.dataset.label;
  dropdown.querySelectorAll('.style-dropdown-option').forEach(function(item) { item.classList.toggle('selected', item === option); });
  const saveButton = document.getElementById('styleSaveButton');
  if (saveButton) {
    saveButton.style.setProperty('--style-preview-accent', option.dataset.color);
    saveButton.style.setProperty('--style-preview-accent-hover', option.dataset.hover);
    saveButton.style.setProperty('--style-preview-on-accent', option.dataset.onAccent);
  }
  dropdown.classList.remove('open');
  button.setAttribute('aria-expanded', 'false');
}
function toggleNewApiKeyVisibility() {
  const input = document.getElementById('new-api-key-value');
  if (!input) return;
  input.type = input.type === 'password' ? 'text' : 'password';
}
async function copyNewApiKey() {
  const input = document.getElementById('new-api-key-value');
  if (!input) return;
  try {
    await navigator.clipboard.writeText(input.value);
  } catch (_error) {
    input.type = 'text';
    input.select();
    document.execCommand('copy');
    input.type = 'password';
  }
}
document.addEventListener('click', function(event) {
  if (event.target && event.target.classList && event.target.classList.contains('token-modal-backdrop')) {
    event.target.classList.remove('active');
  }
  const dropdown = document.getElementById('accentColorDropdown');
  if (dropdown && !dropdown.contains(event.target)) {
    dropdown.classList.remove('open');
    const button = document.getElementById('accent_color_button');
    if (button) button.setAttribute('aria-expanded', 'false');
  }
});
</script>"""

    content = f"""<div class="page-header">
    <div>
        <h1>User Settings</h1>
    </div>
</div>
{flash}{error_html}
{tabs_html}
{general_panel if active_tab == "general" else ""}
{notification_panel(user["id"], broadcast_email_enabled(ctx["settings"])) if active_tab == "notifications" else ""}
{api_panel if active_tab == "api-keys" and api_enabled else ""}
{sessions_panel if active_tab == "sessions" else ""}
{script}"""
    return legacy_page("User Settings", ctx, "user-settings", USER_SETTINGS_STYLE + PASSKEY_DIALOG_STYLE, content)
