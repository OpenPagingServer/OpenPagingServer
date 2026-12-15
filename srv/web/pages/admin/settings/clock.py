"""Server Settings controls for the host clock and the NTP listener."""

from datetime import datetime, timezone
import hmac
import secrets
from zoneinfo import ZoneInfo

from flask import abort, jsonify, redirect, request, session

import ntpd
from srv import system_clock
from srv.web.app import demo_mode_enabled, h, legacy_user_context, query_one, regional_preferences, require_admin, save_setting
from srv.web.regional import DATE_FORMATS, RegionalPreferences, SETTING as REGIONAL_TIME_SETTING
from srv.web.pages.admin.settings.common import settings_page
from srv.web.pages.settings_controls import SETTINGS_DIALOG_STYLE


CLOCK_URL = "/admin/settings/clock"
DATE_URL = CLOCK_URL + "/date-time"
NTP_URL = CLOCK_URL + "/ntp-server"
TOKEN = "clock_settings_csrf"

STYLE = """
<style>
""" + SETTINGS_DIALOG_STYLE + """
.clock-tabs { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:16px; }
.clock-tabs .tab-link { border-bottom:1px solid transparent; border-radius:5px; }
.clock-settings .info-row { gap:16px; }
.clock-settings h2 { margin-top:0; }
.clock-overview { display:flex; align-items:flex-start; justify-content:space-between; gap:16px; flex-wrap:wrap; margin:0 0 16px; }
.clock-display { display:flex; align-items:center; gap:10px; }
.clock-display time { font-size:clamp(1.75rem, 5vw, 2.5rem); font-weight:500; font-variant-numeric:tabular-nums; }
.clock-settings .clock-display button.clock-edit { appearance:none; padding:8px; border:0; border-radius:0; outline:0; background:none; box-shadow:none; color:inherit; font:inherit; cursor:pointer; }
.clock-display .clock-edit:focus-visible { text-decoration:underline; }
.clock-editor { padding:0; border:0; color:inherit; }
.clock-editor::backdrop { background:rgba(0,0,0,.45); }
.clock-editor .mg-modal-actions { padding-bottom:16px; }
.clock-editor button.mg-text-button { background:#E8EEF5; color:#202124; }
@media(prefers-color-scheme:dark) {
    .clock-editor button.mg-text-button { background:#333; color:#E0E0E0; }
}
.clock-settings .clock-row-value { width:min(100%, 28rem); min-width:0; }
.clock-settings .clock-readout { text-align:right; overflow-wrap:anywhere; }
.clock-settings .clock-actions { display:flex; justify-content:flex-end; flex-wrap:wrap; gap:8px; margin-top:14px; }
.clock-settings button.mg-filled-button { border:0; border-radius:999px; }
.clock-editor input[type="date"], .clock-interface-picker summary {
    width:100%; box-sizing:border-box; padding:10px; border:1px solid #CCC;
    border-radius:6px; font:inherit; color:inherit; background:transparent;
}
.clock-editor-fields { display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; }
.clock-editor-time { display:flex; align-items:center; gap:4px; }
.clock-editor .clock-editor-fields :is(input, select) {
    width:auto; min-width:0; max-width:100%; padding:8px;
    font-size:1.125rem; font-variant-numeric:tabular-nums;
}
.clock-editor .clock-editor-time input { width:4.5ch; text-align:center; }
.clock-interface-picker { position:relative; }
.clock-interface-picker summary { display:flex; align-items:center; justify-content:space-between; cursor:pointer; }
.clock-interface-picker summary::-webkit-details-marker { display:none; }
.clock-interface-picker summary i { margin-left:10px; }
.clock-interface-picker[open] summary i { transform:rotate(180deg); }
.clock-interface-options {
    position:absolute; z-index:3; inset:calc(100% + 4px) 0 auto; max-height:15rem; overflow:auto;
    padding:6px; border:1px solid #DDD; border-radius:8px; background:#FFF;
    box-shadow:0 4px 12px rgba(0,0,0,.15);
}
.clock-interface-options .md-checkbox-container { padding:8px; min-height:32px; overflow-wrap:anywhere; }
.clock-interface-options .md-checkbox-container:has(input:disabled) { opacity:.5; cursor:default; }
.clock-interface-options input:disabled ~ .md-checkmark { background:#777; border-color:#777; }
.clock-interface-options input:focus-visible ~ .md-checkmark,
.clock-settings .switch input:focus-visible + .slider { outline:2px solid var(--ops-accent); outline-offset:3px; }
.clock-listener-status { margin-top:12px; overflow-wrap:anywhere; }
#clock-ntp-warnings { white-space:pre-line; }
@media(max-width:600px) {
    .clock-settings .clock-field-row { flex-wrap:wrap; gap:6px; }
    .clock-settings .clock-row-value { width:100%; }
}
@media(prefers-color-scheme:dark) {
    .clock-editor input[type="date"], .clock-interface-picker summary { border-color:#444; color-scheme:dark; }
    .clock-interface-options { background:#252525; border-color:#444; }
    .clock-interface-options input:disabled ~ .md-checkmark:after { border-color:#FFF; }
}
</style>
"""

DATE_SCRIPT = """
document.addEventListener('DOMContentLoaded', () => {
    const clock = document.getElementById('clock-display');
    if (!clock) return;
    const dateText = document.getElementById('clock-date');
    const zoneText = document.getElementById('clock-zone');
    const syncText = document.getElementById('clock-sync-status');
    const edit = document.getElementById('clock-edit');
    const dialog = document.getElementById('clock-editor');
    const pendingPreview = document.getElementById('clock-manual-preview');
    const dateInput = document.getElementById('clock-edit-date');
    const hourInput = document.getElementById('clock-edit-hour');
    const minuteInput = document.getElementById('clock-edit-minute');
    const secondInput = document.getElementById('clock-edit-second');
    const period = document.getElementById('clock-edit-period');
    const editorFields = [dateInput, hourInput, minuteInput, secondInput, period];
    const timeValues = new Map([[hourInput, ''], [minuteInput, ''], [secondInput, '']]);
    const timezone = document.getElementById('clock-timezone');
    const syncMode = document.getElementById('clock-sync');
    const dateFormat = document.getElementById('clock-date-format');
    const hourFormat = document.getElementById('clock-hour-format');
    let epoch = Number(clock.dataset.ms);
    let sampledAt = performance.now();
    let zone = clock.dataset.zone;
    let draft;
    let staged;
    let zoneErrorField;

    function currentTime() {
        return new Date(epoch + performance.now() - sampledAt);
    }

    function inputValue(date, timeZone) {
        const day = OpsRegionalTime.date(date, {timeZone, format: 'ymd'});
        const time = OpsRegionalTime.time(date, {timeZone, hours: '24'});
        return day + 'T' + time;
    }

    function localTarget(value, timeZone) {
        const secondsValue = value.length === 16 ? value + ':00' : value;
        const wall = Date.parse(secondsValue + 'Z');
        if (!Number.isFinite(wall)) return null;
        const candidates = new Set();
        for (const offset of [-86400000, 86400000]) {
            const sample = wall + offset;
            const local = Date.parse(inputValue(new Date(sample), timeZone) + 'Z');
            const target = wall - (local - sample);
            if (inputValue(new Date(target), timeZone) === secondsValue) candidates.add(target);
        }
        return candidates.size === 1 ? [...candidates][0] : null;
    }

    function targetTime(editing) {
        return new Date(editing.target + performance.now() - editing.started);
    }

    function renderEditor(now, initialize = false) {
        const [day, time] = inputValue(now, timezone.value).split('T');
        const [hour, minute, second] = time.split(':');
        const localHour = Number(hour);
        const values = [day, period.hidden ? hour : String(localHour % 12 || 12), minute, second,
            localHour < 12 ? 'AM' : 'PM'];
        editorFields.forEach((field, index) => {
            if (initialize || (document.activeElement !== field && field.validity.valid)) {
                if (field.value !== values[index]) field.value = values[index];
                if (timeValues.has(field)) timeValues.set(field, field.value);
            }
        });
    }

    function tick() {
        const now = currentTime();
        clock.textContent = OpsRegionalTime.time(now, {timeZone: zone, hours: hourFormat.value});
        clock.dateTime = now.toISOString();
        dateText.textContent = OpsRegionalTime.date(now, {timeZone: zone, format: dateFormat.value});
        if (dialog.open) renderEditor(targetTime(draft));
        pendingPreview.hidden = !staged;
        if (staged) {
            pendingPreview.textContent = 'Time to save: ' + OpsRegionalTime.dateTime(targetTime(staged), {
                timeZone: timezone.value, format: dateFormat.value, hours: hourFormat.value
            });
        }
    }

    function updateDraft(event) {
        const field = event.currentTarget;
        if (timeValues.has(field)) {
            if (field.validity.patternMismatch) {
                field.value = timeValues.get(field);
                return;
            }
            timeValues.set(field, field.value);
        }
        zoneErrorField?.setCustomValidity('');
        zoneErrorField = null;
        if (editorFields.some(field => !field.validity.valid)) return;
        const hour = Number(hourInput.value);
        const localHour = period.hidden ? hour : hour % 12 + (period.value === 'PM' ? 12 : 0);
        const time = [localHour, Number(minuteInput.value), Number(secondInput.value)]
            .map(part => String(part).padStart(2, '0')).join(':');
        const value = dateInput.value + 'T' + time;
        const target = localTarget(value, timezone.value);
        if (target === null) {
            zoneErrorField = field;
            zoneErrorField.setCustomValidity('Choose a time that occurs once in this time zone.');
            return;
        }
        draft = {value, target, started: performance.now()};
        tick();
    }

    edit.addEventListener('click', () => {
        zoneErrorField?.setCustomValidity('');
        zoneErrorField = null;
        period.hidden = hourFormat.value !== '12';
        hourInput.pattern = period.hidden ? '[0-9]|[01][0-9]|2[0-3]' : '0?[1-9]|1[0-2]';
        const target = Math.floor(currentTime().getTime() / 1000) * 1000;
        draft = staged || {value: inputValue(new Date(target), timezone.value), target, started: performance.now()};
        renderEditor(targetTime(draft), true);
        dialog.showModal();
    });
    editorFields.forEach(field => field.addEventListener('input', updateDraft));
    const useTime = () => {
        if (!editorFields.every(field => field.reportValidity())) return;
        if (localTarget(draft.value, timezone.value) === null) {
            zoneErrorField = dateInput;
            dateInput.setCustomValidity('Choose a time that occurs once in this time zone.');
            dateInput.reportValidity();
            return;
        }
        staged = draft;
        dialog.close();
        tick();
    };
    document.getElementById('clock-use-time').addEventListener('click', useTime);
    document.getElementById('clock-cancel-time').addEventListener('click', () => dialog.close());
    dialog.addEventListener('keydown', event => {
        if (event.key === 'Enter' && editorFields.includes(event.target)) {
            event.preventDefault();
            useTime();
        }
    });
    clock.closest('form').addEventListener('submit', () => {
        document.getElementById('clock-manual-time').value = staged ? staged.value : '';
        document.getElementById('clock-manual-elapsed').value = staged
            ? Math.floor((performance.now() - staged.started) / 1000) : 0;
    });
    timezone.addEventListener('change', () => {
        staged = null;
        tick();
    });
    syncMode?.addEventListener('change', () => {
        edit.hidden = syncMode.value === '1';
        if (edit.hidden) {
            staged = null;
            if (dialog.open) dialog.close();
            tick();
        }
    });
    dateFormat.addEventListener('change', tick);
    hourFormat.addEventListener('change', tick);
    const restore = document.getElementById('clock-restore_servers');
    restore?.addEventListener('change', () => {
        for (const id of ['clock-primary', 'clock-fallback']) {
            document.getElementById(id).disabled = restore.checked;
        }
    });

    let pending = false;
    async function refresh() {
        if (document.hidden || pending) return;
        pending = true;
        try {
            const sentAt = performance.now();
            const response = await fetch(clock.dataset.url, {cache: 'no-store'});
            if (!response.ok) return;
            const data = await response.json();
            epoch = data.epoch_ms;
            sampledAt = (sentAt + performance.now()) / 2;
            zone = data.zone;
            zoneText.textContent = zone;
            syncText.textContent = data.synchronized ? 'Synchronized' : 'Unsynchronized';
            tick();
        } catch {
            // The clock keeps ticking from the last server reading.
        } finally {
            pending = false;
        }
    }

    tick();
    refresh();
    window.setInterval(tick, 250);
    window.setInterval(refresh, 15000);
    document.addEventListener('visibilitychange', refresh);
});
"""


NTP_SCRIPT = r"""
document.addEventListener('DOMContentLoaded', () => {
    const picker = document.querySelector('.clock-interface-picker');
    if (!picker) return;
    const summary = picker.querySelector('summary');
    const any = picker.querySelector('[name="interface_any"]');
    const interfaces = [...picker.querySelectorAll('[name="interface"]')];
    const selection = document.getElementById('clock-interface-selection');

    function showSelection() {
        const checked = interfaces.filter((input) => input.checked);
        selection.textContent = any.checked ? 'Any'
            : checked.length === 1 ? checked[0].value
            : checked.length > 1 ? checked.length + ' selected' : 'Select interfaces';
    }
    any.addEventListener('change', () => {
        interfaces.forEach((input) => {
            if (any.checked) input.dataset.selected = String(input.checked);
            input.checked = any.checked || input.dataset.selected === 'true';
            input.disabled = any.checked;
        });
        showSelection();
    });
    interfaces.forEach((input) => input.addEventListener('change', showSelection));
    document.addEventListener('click', (event) => {
        if (picker.open && !picker.contains(event.target)) picker.open = false;
    });
    picker.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && picker.open) {
            picker.open = false;
            summary.focus();
        }
    });

    const status = document.getElementById('clock-ntp-status');
    const warnings = document.getElementById('clock-ntp-warnings');
    let pending = false;
    async function refresh() {
        if (document.hidden || pending) return;
        pending = true;
        try {
            const response = await fetch(status.dataset.url, {cache: 'no-store'});
            if (!response.ok) return;
            const data = await response.json();
            const problems = data.errors.join('\n');
            if (status.textContent !== data.label) status.textContent = data.label;
            if (warnings.textContent !== problems) warnings.textContent = problems;
            warnings.hidden = !problems;
        } catch {
            // Retain the most recent result and retry at the next interval.
        } finally {
            pending = false;
        }
    }
    window.setInterval(refresh, 5000);
    document.addEventListener('visibilitychange', refresh);
});
"""


def hidden_fields(token):
    return f'<input type="hidden" name="csrf_token" value="{h(token)}">'


def option(value, label, selected):
    return f'<option value="{h(value)}"{" selected" if selected else ""}>{h(label)}</option>'


def readout(label, value):
    return f'<div class="info-row"><span class="info-label">{h(label)}</span><span class="clock-readout">{h(value)}</span></div>'


def field_row(label, field_id, control, description=""):
    details = f'<span class="info-description">{h(description)}</span>' if description else ""
    return f"""<div class="info-row clock-field-row">
        <label for="{h(field_id)}" class="info-label">{h(label)}{details}</label>
        <div class="clock-row-value">{control}</div>
    </div>"""


def date_time_body(state, token):
    zone = state["Timezone"]
    now = datetime.now(ZoneInfo(zone))
    zones = system_clock.time_zones()
    if zone not in zones:
        zones.insert(0, zone)
    zone_options = "".join(option(item, item, item == zone) for item in zones)
    rtc_local = state.get("LocalRTC") == "yes"
    rtc_options = option("0", "UTC", not rtc_local) + option("1", "Local time", rtc_local)
    auto = state.get("NTP") == "yes"
    sync_options = option("1", "On", auto) + option("0", "Off", not auto)
    sync_row = (
        field_row("Automatic time synchronization", "clock-sync", f'<select id="clock-sync" name="sync">{sync_options}</select>')
        if state.get("CanNTP") == "yes" else readout("Automatic time synchronization", "Unavailable")
    )
    rtc = state.get("RTCTimeUSec")
    rtc_row = readout("Hardware clock", rtc) if rtc and rtc != "n/a" else ""
    zone_select = f'<select id="clock-timezone" name="timezone">{zone_options}</select>'
    rtc_select = f'<select id="clock-rtc" name="rtc">{rtc_options}</select>'
    regional = regional_preferences()
    date_options = "".join(option(key, label, key == regional.date_format) for key, (label, _) in DATE_FORMATS.items())
    hour_options = option("12", "12-hour", regional.hour_format == "12") + option("24", "24-hour", regional.hour_format == "24")
    date_select = f'<select id="clock-date-format" name="date_format">{date_options}</select>'
    hour_select = f'<select id="clock-hour-format" name="hour_format">{hour_options}</select>'
    synchronized = "Synchronized" if state.get("NTPSynchronized") == "yes" else "Unsynchronized"
    return f"""<form class="login-settings clock-settings" method="post">
        {hidden_fields(token)}
        <input type="hidden" id="clock-manual-time" name="manual_time">
        <input type="hidden" id="clock-manual-elapsed" name="manual_elapsed" value="0">
        <div class="clock-overview">
            <div>
                <div class="clock-display">
                    <time id="clock-display" datetime="{h(now.isoformat())}" data-ms="{int(now.timestamp() * 1000)}"
                          data-zone="{h(zone)}" data-url="{DATE_URL}?status=1">{h(regional.time_text(now))}</time>
                    <button type="button" id="clock-edit" class="clock-edit" aria-label="Edit date and time"
                            aria-haspopup="dialog" aria-controls="clock-editor" title="Edit date and time"{" hidden" if auto else ""}>
                        <i class="fa-solid fa-pen-to-square" aria-hidden="true"></i>
                    </button>
                </div>
                <div class="info-description"><span id="clock-date">{h(regional.date_text(now))}</span>
                    · <span id="clock-zone">{h(zone)}</span></div>
            </div>
        </div>
        <div id="clock-manual-preview" class="info-description" hidden></div>
        <div class="info-card">
            {field_row("Time zone", "clock-timezone", zone_select)}
            {field_row("Hardware clock mode", "clock-rtc", rtc_select)}
            {rtc_row}
        </div>
        {time_servers_body(sync_row, synchronized)}
        <div class="info-card">
            <h2>Regional settings</h2>
            {field_row("Date format", "clock-date-format", date_select)}
            {field_row("Time format", "clock-hour-format", hour_select)}
        </div>
        <div class="clock-actions"><button class="mg-filled-button" type="submit">Save</button></div>
    </form>
        <dialog id="clock-editor" class="login-settings clock-settings clock-editor mg-modal small" aria-labelledby="clock-editor-title">
            <div class="mg-modal-header"><h3 id="clock-editor-title" tabindex="-1" autofocus>Set date and time</h3></div>
            <div class="mg-modal-body">
                <div id="clock-edit-label" class="info-label">Local date and time</div>
                <div class="clock-editor-fields" role="group" aria-labelledby="clock-edit-label">
                    <input id="clock-edit-date" type="date" aria-label="Date" required>
                    <div class="clock-editor-time">
                        <input id="clock-edit-hour" type="text" inputmode="numeric" maxlength="2" aria-label="Hour" required>
                        <span aria-hidden="true">:</span>
                        <input id="clock-edit-minute" type="text" inputmode="numeric" maxlength="2" pattern="[0-5]?[0-9]" aria-label="Minute" required>
                        <span aria-hidden="true">:</span>
                        <input id="clock-edit-second" type="text" inputmode="numeric" maxlength="2" pattern="[0-5]?[0-9]" aria-label="Second" required>
                        <select id="clock-edit-period" aria-label="AM or PM"><option>AM</option><option>PM</option></select>
                    </div>
                </div>
            </div>
            <div class="mg-modal-actions">
                <button id="clock-cancel-time" class="mg-text-button" type="button">Cancel</button>
                <button id="clock-use-time" class="mg-filled-button" type="button">Use this time</button>
            </div>
        </dialog>"""


def time_servers_body(sync_row, synchronized):
    sync_status = f"""<div class="info-row"><span class="info-label">Synchronization</span>
        <span class="clock-readout" id="clock-sync-status">{synchronized}</span></div>"""
    if not system_clock.timesyncd_installed():
        return f"""<div class="info-card"><h2>Time servers</h2>
            {sync_row}
            {sync_status}
            <p>Use the host’s time synchronization service to configure upstream servers.</p></div>"""
    status = system_clock.timesyncd_status()
    override = system_clock.configured_time_servers()
    values = override if override is not None else system_clock.effective_time_servers(status)
    current = status.get("ServerName") or "None"
    link_servers = status.get("LinkNTPServers") or "None"
    primary = f'<input id="clock-primary" type="text" name="primary" maxlength="4096" value="{h(values.get("NTP", ""))}">'
    fallback = f'<input id="clock-fallback" type="text" name="fallback" maxlength="4096" value="{h(values.get("FallbackNTP", ""))}">'
    restore = switch_row("restore_servers", "Restore system time servers", False) if override is not None else ""
    return f"""<div class="info-card">
        <h2>Time servers</h2>
        {sync_row}
        {sync_status}
        {readout("Active server", current)}
        {readout("Servers supplied by network interfaces", link_servers)}
        {field_row("Primary NTP servers", "clock-primary", primary, "Enter space-separated host names or IP addresses.")}
        {field_row("Fallback NTP servers", "clock-fallback", fallback)}
        {restore}
    </div>"""


def switch_row(name, label, checked, description=""):
    details = f'<span class="info-description" id="clock-{name}-description">{h(description)}</span>' if description else ""
    described = f' aria-describedby="clock-{name}-description"' if description else ""
    return f"""<div class="info-row">
        <span><label class="info-label" for="clock-{h(name)}">{h(label)}</label>{details}</span>
        <label class="switch"><input type="checkbox" id="clock-{h(name)}" name="{h(name)}"{described}{" checked" if checked else ""}>
            <span class="slider"></span></label>
    </div>"""


def interface_option(name, value, label, checked, disabled=False, description=""):
    return f"""<label class="md-checkbox-container">
        <input type="checkbox" name="{h(name)}" value="{h(value)}"{" checked" if checked else ""}{" disabled" if disabled else ""}>
        <span class="md-checkmark"></span>
        <span class="md-checkbox-text">{h(label)}
            {f'<span class="info-description">{h(description)}</span>' if description else ""}</span>
    </label>"""


def interface_picker(config, adapters):
    any_interface = config.interfaces is None
    selected = config.interfaces or ()
    if any_interface:
        summary = "Any"
    elif len(selected) == 1:
        summary = selected[0]
    else:
        summary = f"{len(selected)} selected" if selected else "Select interfaces"
    choices = [interface_option("interface_any", "1", "Any", any_interface)]
    for name in sorted(adapters.keys() | set(selected), key=str.casefold):
        addresses = ", ".join(address for _, address, _ in adapters.get(name, ())) or "No active IP address"
        choices.append(interface_option("interface", name, name, any_interface or name in selected, any_interface, addresses))
    return f"""<div class="info-row clock-field-row">
        <span class="info-label" id="clock-interface-label">Listening interfaces</span>
        <details class="clock-row-value clock-interface-picker">
            <summary aria-labelledby="clock-interface-label clock-interface-selection">
                <span id="clock-interface-selection">{h(summary)}</span><i class="fa-solid fa-chevron-down" aria-hidden="true"></i>
            </summary>
            <div class="clock-interface-options" role="group" aria-labelledby="clock-interface-label">{"".join(choices)}</div>
        </details>
    </div>"""


def ntp_body(token):
    row = query_one("SELECT value FROM systemsettings WHERE parameter=%s", (ntpd.SETTING,))
    config = ntpd.Configuration.from_value(row["value"] if row else None)
    adapters = ntpd.interface_addresses()
    label, _, errors = ntpd.server.status
    port = f'<input id="clock-port" type="number" name="port" min="1" max="65535" value="{config.port}" required>'
    return f"""<form class="info-card login-settings clock-settings" method="post">
        <h2>NTP Server</h2>
        {hidden_fields(token)}
        {switch_row("enabled", "Enable NTP server", config.enabled)}
        {field_row("UDP port", "clock-port", port)}
        {interface_picker(config, adapters)}
        {switch_row("allow_local", "Serve local time when synchronization cannot be verified", config.allow_local_clock,
            "When automatic synchronization is off, the manually set system clock is served at stratum 10.")}
        <div class="clock-listener-status info-description" role="status">
            <span id="clock-ntp-status" data-url="{NTP_URL}?status=1">{h(label)}</span>
            <div id="clock-ntp-warnings"{"" if errors else " hidden"}>{h(chr(10).join(errors))}</div>
        </div>
        <div class="clock-actions"><button class="mg-filled-button" type="submit">Save NTP server settings</button></div>
    </form>"""


def save_ntp():
    try:
        port = int(request.form.get("port", ""))
    except ValueError as exc:
        raise ValueError("Enter a UDP port from 1 to 65535.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("Enter a UDP port from 1 to 65535.")
    enabled = "enabled" in request.form
    interfaces = None
    if "interface_any" not in request.form:
        interfaces = tuple(sorted(set(request.form.getlist("interface"))))
        if enabled and not interfaces:
            raise ValueError("Select at least one listening interface.")
        if interfaces:
            row = query_one("SELECT value FROM systemsettings WHERE parameter=%s", (ntpd.SETTING,))
            old = ntpd.Configuration.from_value(row["value"] if row else None)
            if set(interfaces) - (ntpd.interface_addresses().keys() | set(old.interfaces or ())):
                raise ValueError("Choose interfaces listed on the NTP Server page.")
    config = ntpd.Configuration(enabled, port, interfaces, "allow_local" in request.form)
    save_setting(ntpd.SETTING, config.to_value(), "Built-in NTP server configuration")
    ntpd.server.refresh_requested.set()


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    path = request.path.rstrip("/")
    ntp = path == NTP_URL
    ntp_available = ntpd.available()
    if ntp and request.method == "GET" and request.args.get("status") == "1":
        if not ntp_available:
            abort(404)
        label, _, errors = ntpd.server.status
        return jsonify(label=label, errors=errors), 200, {"Cache-Control": "no-store"}
    state = system_clock.host_clock()
    date_available = bool(state.get("Timezone"))
    if not (date_available or ntp_available):
        abort(404)
    if path == CLOCK_URL:
        return redirect(DATE_URL if date_available else NTP_URL)
    if not (ntp_available if ntp else date_available):
        abort(404)
    if not ntp and request.method == "GET" and request.args.get("status") == "1":
        return jsonify(
            epoch_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
            zone=state["Timezone"],
            synchronized=state.get("NTPSynchronized") == "yes",
        ), 200, {"Cache-Control": "no-store"}

    token = session.get(TOKEN)
    if not token:
        token = secrets.token_urlsafe(32)
        session[TOKEN] = token

    message = session.pop("clock_settings_message", "")
    error = ""
    if request.method == "POST":
        if demo_mode_enabled():
            abort(403)
        supplied = request.form.get("csrf_token", "")
        if not supplied.isascii() or not hmac.compare_digest(token, supplied):
            abort(403)
        try:
            if ntp:
                save_ntp()
                message = "NTP settings saved. Listener changes can take a few seconds."
            else:
                servers = None
                if "primary" in request.form and "fallback" in request.form:
                    servers = (request.form["primary"], request.form["fallback"])
                regional = RegionalPreferences.from_fields(request.form.get("date_format"), request.form.get("hour_format"))
                elapsed = int(request.form.get("manual_elapsed", "0"))
                system_clock.save_clock_settings(
                    request.form.get("timezone", ""), request.form.get("rtc", ""),
                    sync_mode=request.form.get("sync"), manual_time=request.form.get("manual_time", ""),
                    servers=servers, restore_servers="restore_servers" in request.form, elapsed=elapsed,
                )
                if regional != regional_preferences():
                    save_setting(REGIONAL_TIME_SETTING, regional.to_value(), "System-wide date and time display formats")
                message = "Clock settings saved."
            session["clock_settings_message"] = message
            return redirect(NTP_URL if ntp else DATE_URL, code=303)
        except (ValueError, OSError, system_clock.ClockError) as exc:
            error = str(exc)
            if not ntp:
                state = system_clock.host_clock() or state
        finally:
            if not ntp:
                ntpd.server.refresh_requested.set()

    date_link = f'<a href="{DATE_URL}" class="tab-link">Date &amp; Time</a>' if date_available else ""
    ntp_link = f'<a href="{NTP_URL}" class="tab-link">NTP Server</a>' if ntp_available else ""
    active = 'class="tab-link active" aria-current="page"'
    if ntp:
        ntp_link = ntp_link.replace('class="tab-link"', active)
    else:
        date_link = date_link.replace('class="tab-link"', active)
    notice = f'<p role="alert">{h(error)}</p>' if error else f'<p role="status">{h(message)}</p>' if message else ""
    try:
        content = ntp_body(token) if ntp else date_time_body(state, token)
    except (OSError, system_clock.ClockError) as exc:
        content = f'<p role="alert">{h(exc)}</p>'
    body = f'{STYLE}<nav class="clock-tabs" aria-label="Clock settings">{date_link}{ntp_link}</nav>{notice}{content}'
    page = settings_page("Clock Settings", legacy_user_context(user), "clock", body, NTP_SCRIPT if ntp else DATE_SCRIPT)
    return (page, 400) if error else page

