from srv.web.app import *
from srv.web.pages.admin.settings.common import settings_page


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    data = settings()
    if request.method == "POST":
        if demo_mode_enabled():
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify(status="error", message="Demo Mode is enabled.")
            return demo_mode_page("Polices", legacy_user_context(user), "settings", "settings")
        allow_user_custom_css = "1" if request.form.get("allow_user_custom_css") else "0"
        disable_all_recipients = "1" if request.form.get("disable_all_recipients") else "0"
        play_recording_tone = "1" if request.form.get("play_recording_tone") else "0"
        page_time_limit = "0"
        if request.form.get("page_time_limit_enabled"):
            unit = request.form.get("page_time_limit_unit")
            try:
                duration = int(request.form.get("page_time_limit_duration", ""))
                if duration <= 0 or unit not in {"seconds", "minutes"}:
                    raise ValueError
                page_time_limit = str(duration * (60 if unit == "minutes" else 1))
            except ValueError:
                return jsonify(status="error", message="Enter a positive whole number of seconds or minutes."), 400
        save_setting(
            "allow_user_custom_css",
            allow_user_custom_css,
            "Allow users to set their own custom CSS (0/1)",
        )
        save_setting("disable_all_recipients", disable_all_recipients, "")
        save_setting("enable_scheduled_broadcasts", "1" if request.form.get("enable_scheduled_broadcasts") else "0",
                     "Enable scheduled broadcasts (0/1)")
        save_setting("allow_senders_stop_broadcasts", "1" if request.form.get("allow_senders_stop_broadcasts") else "0",
                     "Allow senders to stop their own broadcasts (0/1)")
        save_setting("allow_user_ui_font", "1" if request.form.get("allow_user_ui_font") else "0", "Allow users to change their UI font (0/1)")
        save_setting("play_recording_tone", play_recording_tone, "Play a periodic tone to callers on recorded SIP pages (0/1)")
        save_setting("page_time_limit_seconds", page_time_limit, "Maximum live page duration in seconds (0 disables)")
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(status="success")
        return redirect("/admin/settings/polices")

    ctx = legacy_user_context(user)
    checked = " checked" if data.get("allow_user_custom_css", "0") == "1" else ""
    font_checked = " checked" if data.get("allow_user_ui_font") == "1" else ""
    scheduled_checked = " checked" if data.get("enable_scheduled_broadcasts", "1") == "1" else ""
    stop_own_checked = " checked" if data.get("allow_senders_stop_broadcasts") == "1" else ""
    all_recipients_checked = " checked" if data.get("disable_all_recipients", "0") == "1" else ""
    recording_tone_checked = " checked" if data.get("play_recording_tone", "1") == "1" else ""
    try:
        page_time_limit = max(0, int(data.get("page_time_limit_seconds", "0")))
    except (TypeError, ValueError):
        page_time_limit = 0
    time_limit_checked = " checked" if page_time_limit else ""
    time_limit_hidden = "" if page_time_limit else " hidden"
    use_minutes = page_time_limit % 60 == 0
    duration = (page_time_limit // 60 or 5) if use_minutes else page_time_limit
    seconds_selected = "" if use_minutes else " selected"
    minutes_selected = " selected" if use_minutes else ""
    body = f"""
    <style>
        #policesSettingsForm .info-row {{ margin:0; column-gap:16px; }}
        #policesSettingsForm label.info-row {{ cursor:pointer; }}
        #policesSettingsForm .info-label {{ min-width:0; margin:0; }}
        #policesSettingsForm .switch {{ flex:none; margin:0; }}
        #policesSettingsForm .switch input:focus-visible + .slider {{ outline:2px solid var(--ops-accent); outline-offset:3px; }}
    </style>
    <div id="polices" class="tab-content active">
        <div class="info-card login-settings">
            <form id="policesSettingsForm">
                <label class="info-row">
                    <span class="info-label">Allow users to set their own custom CSS</span>
                    <span class="switch"><input type="checkbox" name="allow_user_custom_css" id="allowUserCustomCssToggle"{checked}><span class="slider"></span></span>
                </label>
                <label class="info-row">
                    <span class="info-label">Allow user to change their UI font</span>
                    <span class="switch"><input type="checkbox" name="allow_user_ui_font"{font_checked}><span class="slider"></span></span>
                </label>
                <label class="info-row">
                    <span class="info-label">Enable scheduled broadcasts</span>
                    <span class="switch"><input type="checkbox" name="enable_scheduled_broadcasts"{scheduled_checked}><span class="slider"></span></span>
                </label>
                <label class="info-row">
                    <span class="info-label">Allow senders to stop their own broadcasts</span>
                    <span class="switch"><input type="checkbox" name="allow_senders_stop_broadcasts"{stop_own_checked}><span class="slider"></span></span>
                </label>
                <label class="info-row">
                    <span class="info-label">Disable sending to all recipients</span>
                    <span class="switch"><input type="checkbox" name="disable_all_recipients" id="disableAllRecipientsToggle"{all_recipients_checked}><span class="slider"></span></span>
                </label>
                <label class="info-row">
                    <span class="info-label">Play a tone to calls being recorded (recommended)</span>
                    <span class="switch"><input type="checkbox" name="play_recording_tone"{recording_tone_checked}><span class="slider"></span></span>
                </label>
                <div class="info-row" style="flex-wrap:wrap;">
                    <label class="info-label" id="pageTimeLimitLabel" for="pageTimeLimitToggle">Time limit for pages</label>
                    <label class="switch"><input type="checkbox" name="page_time_limit_enabled" id="pageTimeLimitToggle" aria-labelledby="pageTimeLimitLabel" aria-controls="pageTimeLimitFields"{time_limit_checked}><span class="slider"></span></label>
                    <div id="pageTimeLimitFields" style="flex-basis:100%; text-align:right; margin-top:8px;"{time_limit_hidden}>
                        <span style="display:inline-flex; gap:8px;">
                            <input type="number" name="page_time_limit_duration" aria-label="Page time limit" min="1" step="1" value="{duration}" style="width:7em;">
                            <select name="page_time_limit_unit" aria-label="Time unit" style="width:auto;">
                                <option value="seconds"{seconds_selected}>Seconds</option>
                                <option value="minutes"{minutes_selected}>Minutes</option>
                            </select>
                        </span>
                    </div>
                </div>
                <div style="margin-top:20px; display:flex; align-items:center;">
                    <button type="button" id="savePolicesBtn">Save Settings</button>
                    <span id="polices-save-status" class="save-status"></span>
                </div>
            </form>
        </div>
    </div>"""
    script = """
document.addEventListener('DOMContentLoaded', function(){
  const timeLimitToggle = document.getElementById('pageTimeLimitToggle');
  const timeLimitFields = document.getElementById('pageTimeLimitFields');
  timeLimitToggle.addEventListener('change', () => {
    timeLimitFields.hidden = !timeLimitToggle.checked;
  });
  postSettings('policesSettingsForm','savePolicesBtn','polices-save-status','Policy settings saved.', false);
});
"""
    return settings_page("Polices", ctx, "polices", body, script)
