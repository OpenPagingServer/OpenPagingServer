from srv.web.app import *
from srv.web.pages.admin.settings.common import settings_page


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    if request.method == "POST":
        if demo_mode_enabled():
            return jsonify(status="error", message="Demo Mode is enabled."), 403
        action = str(request.form.get("action") or "").strip()
        if action == "save_system":
            enabled = "1" if request.form.get("sound_system_enabled") == "1" else "0"
            direct_bridge = "1" if request.form.get("allow_direct_line_bridge") == "1" else "0"
            if enabled == "0":
                result = endpoint_ipc("DELETE_SOUND_CARD_ENDPOINTS")
                if not result.get("ok"):
                    return jsonify(status="error", message=result.get("error") or "Unable to remove sound card endpoints."), 503
            save_setting("sound_system_enabled", enabled, "Enable the sound card output system (0/1)")
            save_setting("allow_direct_line_bridge", direct_bridge, "Allow direct bridging of Line-in and Line-out (0/1)")
            return jsonify(status="success", enabled=enabled, direct_bridge=direct_bridge)
        if action == "set_volume":
            volume = str(request.form.get("volume") or "").strip()
            if not volume.isdigit() or not 0 <= int(volume) <= 100:
                return jsonify(status="error", message="Choose a system master volume from 0 to 100."), 400
            result = endpoint_ipc(f"SET_SOUND_MASTER_VOLUME {volume}")
            if not result.get("ok"):
                return jsonify(status="error", message=result.get("error") or "Unable to change system master volume."), 400
            return jsonify(status="success", volume=result.get("volume", int(volume)))
        if action == "set_device_volume":
            volume = str(request.form.get("volume") or "").strip()
            token = str(request.form.get("token") or "").strip()
            direction = str(request.form.get("direction") or "").strip().lower()
            if not token or direction not in {"input", "output"} or not volume.isdigit() or not 0 <= int(volume) <= 100:
                return jsonify(status="error", message="Choose a device volume from 0 to 100."), 400
            command = "SET_SOUND_CARD_INPUT_VOLUME" if direction == "input" else "SET_SOUND_CARD_VOLUME"
            result = endpoint_ipc(f"{command} {token} {volume}")
            if not result.get("ok"):
                return jsonify(status="error", message=result.get("error") or "Unable to change sound card volume."), 400
            return jsonify(status="success", volume=result.get("volume", int(volume)))
        return jsonify(status="error", message="Unknown sound card setting."), 400

    ctx = legacy_user_context(user)
    data = settings()
    enabled = data.get("sound_system_enabled", "1") != "0"
    direct_bridge = data.get("allow_direct_line_bridge", "1") == "1"
    system_result = endpoint_ipc("GET_SOUND_SYSTEM")
    master_volume = system_result.get("volume") if system_result.get("ok") else None
    output_result = endpoint_ipc("LIST_SOUND_CARD_OUTPUTS")
    input_result = endpoint_ipc("LIST_SOUND_CARD_INPUTS")
    sound_outputs = output_result.get("outputs") or [] if output_result.get("ok") else []
    sound_inputs = input_result.get("inputs") or [] if input_result.get("ok") else []
    def device_volume_rows(devices, direction):
        rows = []
        for device in devices:
            value = device.get("volume")
            disabled = " disabled" if value is None else ""
            display_value = int(value) if value is not None else 0
            detail = "" if device.get("volume_control") else '<span class="info-description">Mixer volume control unavailable</span>'
            rows.append(f'<div class="sound-device-volume-row"><label for="deviceVolume-{direction}-{h(device.get("token") or "")}">{h(device.get("name") or "Audio device")}</label><input id="deviceVolume-{direction}-{h(device.get("token") or "")}" class="sound-range sound-device-volume" type="range" min="0" max="100" step="1" value="{display_value}" data-direction="{direction}" data-token="{h(device.get("token") or "")}" style="--range-fill:{display_value}%"{disabled}><output>{display_value if value is not None else "—"}{"%" if value is not None else ""}</output>{detail}</div>')
        return "".join(rows) or '<div class="info-description sound-device-empty">No devices found.</div>'
    linein_volume_rows = device_volume_rows(sound_inputs, "input")
    lineout_volume_rows = device_volume_rows(sound_outputs, "output")
    volume_value = master_volume if master_volume is not None else 50
    volume_disabled = " disabled" if master_volume is None else ""
    try:
        endpoint_row = query_one("SELECT COUNT(*) AS total FROM `endpoints-output-soundcard`")
        sound_card_endpoint_count = int((endpoint_row or {}).get("total") or 0)
    except Exception:
        sound_card_endpoint_count = 0
    enabled_options = "<option value=\"1\" selected>ALSA</option><option value=\"0\">Disabled</option>" if enabled else "<option value=\"1\">ALSA</option><option value=\"0\" selected>Disabled</option>"
    error_html = f'<div class="info-description">{h(system_result.get("error") or "Unable to read the current ALSA system master volume.")}</div>' if not system_result.get("ok") else ""
    body = f"""
    <div id="sound-card" class="tab-content active">
        <div class="info-card login-settings">
            <form id="soundSystemForm">
                <div class="info-row">
                    <label class="info-label" for="soundSystem">Sound system</label>
                    <select id="soundSystem" name="sound_system_enabled">{enabled_options}</select>
                </div>
            <div class="info-row sound-master-volume" style="margin-top:18px;">
                <label class="info-label sound-volume-title" for="masterVolume">System master volume</label>
                <div class="sound-master-volume-control">
                    <input id="masterVolume" class="sound-range" type="range" min="0" max="100" step="1" value="{h(volume_value)}"{volume_disabled} style="--range-fill:{h(volume_value)}%;">
                    <output id="masterVolumeValue" for="masterVolume">{h(volume_value)}%</output>
                </div>
            </div>
            <div class="info-row sound-device-volume-list">
                <div class="info-label sound-volume-title">Sound card volumes</div>
                <div class="sound-device-volume-groups">
                    <section><h3>Line-in</h3>{linein_volume_rows}</section>
                    <section><h3>Line-out</h3>{lineout_volume_rows}</section>
                </div>
            </div>
            <div class="info-row" style="margin-top:18px;">
                <label class="md-checkbox-container"><input type="checkbox" name="allow_direct_line_bridge" value="1"{" checked" if direct_bridge else ""}><span class="md-checkmark"></span><span class="md-checkbox-text">Allow direct bridging of Line-in and Line-out</span></label>
                <div class="info-description">Used when a Line-in endpoint is broadcasting to a Line-out endpoint.</div>
            </div>
            <div style="margin-top:20px;display:flex;align-items:center;gap:12px;">
                <button type="submit" id="saveSoundSystemBtn">Save</button>
                <span id="sound-system-save-status" class="save-status"></span>
            </div>
            {error_html}
            </form>
        </div>
    </div>"""
    body = body.replace("<div id=\"sound-card\"", "<style>.sound-master-volume,.sound-device-volume-list{display:flex;flex-direction:column;align-items:stretch;gap:8px;width:100%}.sound-volume-title{display:block;width:100%}.sound-master-volume-control{display:flex;align-items:center;gap:14px;width:100%}.sound-master-volume-control output{min-width:45px;text-align:right}.sound-device-volume-groups{display:grid;gap:18px;width:100%}.sound-device-volume-groups h3{margin:4px 0 8px 28px;font-size:1rem}.sound-device-volume-row{display:grid;grid-template-columns:minmax(140px,220px) minmax(120px,1fr) 45px minmax(140px,auto);align-items:center;gap:12px;margin:8px 0 8px 42px}.sound-device-volume-row output{text-align:right}.sound-device-empty{margin-left:42px}.sound-range{appearance:none;-webkit-appearance:none;display:block;box-sizing:border-box;width:100%;height:24px;padding:0!important;margin:0;border:0;border-radius:0;background:transparent;accent-color:var(--ops-accent);cursor:pointer;--sound-accent-soft:color-mix(in srgb,var(--ops-accent) 45%,#fff)}.sound-range:disabled{cursor:not-allowed}.sound-range::-webkit-slider-runnable-track{height:6px;border-radius:999px;background:linear-gradient(to right,var(--sound-accent-soft) 0,var(--sound-accent-soft) var(--range-fill),#c4c4c4 var(--range-fill),#c4c4c4 100%)}.sound-range::-webkit-slider-thumb{appearance:none;-webkit-appearance:none;width:16px;height:16px;margin-top:-5px;border:0;border-radius:50%;background:var(--ops-accent);box-shadow:none}.sound-range::-moz-range-track{height:6px;border-radius:999px;background:#c4c4c4}.sound-range::-moz-range-progress{height:6px;border-radius:999px;background:var(--sound-accent-soft)}.sound-range::-moz-range-thumb{width:16px;height:16px;border:0;border-radius:50%;background:var(--ops-accent);box-shadow:none}@media(prefers-color-scheme:dark){html[data-theme='system'] .sound-range{--sound-accent-soft:color-mix(in srgb,var(--ops-accent) 45%,#1e1e1e)}html[data-theme='system'] .sound-range::-webkit-slider-runnable-track{background:linear-gradient(to right,var(--sound-accent-soft) 0,var(--sound-accent-soft) var(--range-fill),#555 var(--range-fill),#555 100%)}}html[data-theme='dark'] .sound-range{--sound-accent-soft:color-mix(in srgb,var(--ops-accent) 45%,#1e1e1e)}html[data-theme='dark'] .sound-range::-webkit-slider-runnable-track{background:linear-gradient(to right,var(--sound-accent-soft) 0,var(--sound-accent-soft) var(--range-fill),#555 var(--range-fill),#555 100%)}@media(max-width:700px){.sound-device-volume-row{grid-template-columns:1fr 45px;margin-left:28px}.sound-device-volume-row label{grid-column:1/-1}.sound-device-volume-row .info-description{grid-column:1/-1}}</style><div id=\"sound-card\"", 1)
    script = f"""
document.addEventListener('DOMContentLoaded', function() {{
  var form = document.getElementById('soundSystemForm');
  var system = document.getElementById('soundSystem');
  var saveStatus = document.getElementById('sound-system-save-status');
  var slider = document.getElementById('masterVolume');
  var volumeValue = document.getElementById('masterVolumeValue');
  var volumeTimer = null;
  var initiallyEnabled = {str(enabled).lower()};
  var endpointCount = {sound_card_endpoint_count};
  form.addEventListener('submit', function(event) {{
    event.preventDefault();
    if (initiallyEnabled && system.value === '0' && endpointCount > 0 && !window.confirm('Disabling sound system will delete all sound card endpoints. Continue?')) return;
    var data = new FormData(form);
    data.append('action', 'save_system');
    saveStatus.textContent = 'Saving...';
    fetch(window.location.href, {{method: 'POST', body: data, headers: {{'X-Requested-With': 'XMLHttpRequest'}}}})
      .then(function(response) {{ return response.json().then(function(payload) {{ if (!response.ok) throw new Error(payload.message || 'Unable to save sound system settings.'); return payload; }}); }})
      .then(function(payload) {{
        if (!payload || payload.status !== 'success') throw new Error(payload && payload.message ? payload.message : 'Unable to save sound system settings.');
        initiallyEnabled = payload.enabled === '1';
        saveStatus.textContent = 'Sound system settings saved.';
        window.setTimeout(function() {{ window.location.reload(); }}, 500);
      }})
      .catch(function(error) {{ saveStatus.textContent = error.message || 'Unable to save sound system settings.'; }});
  }});
  document.querySelectorAll('.sound-device-volume').forEach(function(deviceSlider) {{
    var timer = null;
    var output = deviceSlider.parentElement.querySelector('output');
    deviceSlider.addEventListener('input', function() {{
      if (blockDemoSettingsChange()) {{
        deviceSlider.value = deviceSlider.defaultValue;
        return;
      }}
      deviceSlider.style.setProperty('--range-fill', deviceSlider.value + '%');
      output.textContent = deviceSlider.value + '%';
      window.clearTimeout(timer);
      timer = window.setTimeout(function() {{
        var data = new FormData();
        data.append('action', 'set_device_volume');
        data.append('direction', deviceSlider.dataset.direction);
        data.append('token', deviceSlider.dataset.token);
        data.append('volume', deviceSlider.value);
        saveStatus.textContent = 'Updating sound card volume...';
        fetch(window.location.href, {{method: 'POST', body: data, headers: {{'X-Requested-With': 'XMLHttpRequest'}}}})
          .then(function(response) {{ return response.json().then(function(payload) {{ if (!response.ok) throw new Error(payload.message || 'Unable to change sound card volume.'); return payload; }}); }})
          .then(function(payload) {{ if (!payload || payload.status !== 'success') throw new Error(payload && payload.message ? payload.message : 'Unable to change sound card volume.'); saveStatus.textContent = 'Sound card volume updated.'; }})
          .catch(function(error) {{ saveStatus.textContent = error.message || 'Unable to change sound card volume.'; }});
      }}, 250);
    }});
  }});
  slider.addEventListener('input', function() {{
    if (blockDemoSettingsChange()) {{
      slider.value = slider.defaultValue;
      return;
    }}
    volumeValue.value = slider.value + '%';
    slider.style.setProperty('--range-fill', slider.value + '%');
    volumeValue.textContent = slider.value + '%';
    window.clearTimeout(volumeTimer);
    volumeTimer = window.setTimeout(function() {{
      var data = new FormData();
      data.append('action', 'set_volume');
      data.append('volume', slider.value);
      saveStatus.textContent = 'Updating system master volume...';
      fetch(window.location.href, {{method: 'POST', body: data, headers: {{'X-Requested-With': 'XMLHttpRequest'}}}})
        .then(function(response) {{ return response.json().then(function(payload) {{ if (!response.ok) throw new Error(payload.message || 'Unable to change system master volume.'); return payload; }}); }})
        .then(function(payload) {{ if (!payload || payload.status !== 'success') throw new Error(payload && payload.message ? payload.message : 'Unable to change system master volume.'); saveStatus.textContent = 'System master volume updated.'; }})
        .catch(function(error) {{ saveStatus.textContent = error.message || 'Unable to change system master volume.'; }});
    }}, 250);
  }});
}});
"""
    return settings_page("Sound card Settings", ctx, "sound-card", body, script)
