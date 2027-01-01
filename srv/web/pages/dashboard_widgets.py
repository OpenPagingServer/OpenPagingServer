import secrets
from urllib.parse import urlencode

from flask import current_app, session

from srv.web.app import (
    DASHBOARD_SYSTEM_STATUS_WIDGET, asset_filename, can_send_messages, filter_message_rows_for_user,
    h, is_admin_user, normalize_color, query_all,
)
from srv.web.pages.messages.recipients import recipient_groups
from srv.web.pages.settings_controls import SETTINGS_CONTROL_STYLE, SETTINGS_DIALOG_STYLE


DATE_FORMATS = (
    ("system", "System default"),
    ("calendar", "Calendar"),
    ("MM/DD/YY", "MM/DD/YY"),
    ("MM/DD/YYYY", "MM/DD/YYYY"),
    ("DD/MM/YY", "DD/MM/YY"),
    ("DD/MM/YYYY", "DD/MM/YYYY"),
    ("YYYY-MM-DD", "YYYY-MM-DD"),
    ("YYYY/MM/DD", "YYYY/MM/DD"),
    ("MM-DD-YYYY", "MM-DD-YYYY"),
    ("DD-MM-YYYY", "DD-MM-YYYY"),
    ("DD.MM.YYYY", "DD.MM.YYYY"),
    ("YYYY.MM.DD", "YYYY.MM.DD"),
    ("short", "Dec 5, 2026"),
    ("long", "December 5, 2026"),
    ("weekday", "Saturday, December 5, 2026"),
)

WIDGET_STYLE = SETTINGS_CONTROL_STYLE + SETTINGS_DIALOG_STYLE + """
.dash-toolbar{display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-bottom:12px}
.dash-toolbar button,.dash-widget-tools button,.dash-widget-picker button{cursor:pointer}
.dash-icon-button{display:inline-grid;place-items:center;min-width:36px;min-height:36px;padding:6px 10px;
  border:0;border-radius:8px;background:transparent;color:inherit}
.dash-icon-button:hover,.dash-icon-button[aria-pressed=true]{background:#8882}
.dash-edit-tools{display:flex;align-items:center;gap:8px}
.dash-widget-picker{position:absolute;right:0;top:calc(100% + 6px);z-index:5;min-width:180px;padding:8px;
  border:1px solid #8886;border-radius:8px;background:Canvas;color:CanvasText;box-shadow:0 4px 16px #0002}
.dash-widget-picker button{display:block;width:100%;text-align:left}
.dash-toolbar,.dash-widget{position:relative}
.dash-widgets{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:12px;align-items:start}
.dash-widget{grid-column:var(--widget-column,1) / span var(--widget-width,12);
  border:1px solid #8885;border-radius:12px;background:#8881;min-width:0;
  min-height:var(--widget-min-height,0px);max-height:var(--widget-max-height,none);
  box-sizing:border-box;padding:14px;display:flex;flex-direction:column}
.dash-widget[data-sized=true]{height:var(--widget-height)}
.dash-widget-body{min-height:0;overflow:auto;flex:1}
.dash-widget-header{flex:none}
.dash-widget-header{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.dash-widget h2{font-size:1.15rem;margin:0;overflow-wrap:anywhere}
.dash-widget-tools{display:flex;gap:6px}
.dash-widget-tools [data-move]{cursor:grab;touch-action:none}
.dash-widget-resize{position:absolute;bottom:2px;right:2px;cursor:nwse-resize;touch-action:none;background:Canvas;color:CanvasText}
.dash-widgets[data-editing=true] .dash-widget{padding-bottom:42px;border-style:dashed}
#content:has(> .dash-empty){display:flex;flex-direction:column}
.dash-empty{flex:1;display:grid;place-content:center;text-align:center;padding:24px}
.dash-empty h1,.dash-empty p{margin:4px 0}
#content:has(#dash-messages:not(:empty),.dash-widget,.dash-widgets[data-editing=true]) > .dash-empty{display:none}
.dash-widget-title{display:flex;align-items:center;gap:4px;min-width:0}
@property --dash-ring-progress{syntax:"<percentage>";inherits:true;initial-value:0%}
@property --dash-ring-color{syntax:"<color>";inherits:true;initial-value:#2da66a}
.dash-system-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin:0}
.dash-system-metric{display:flex;flex-direction:column;align-items:center;gap:5px;min-width:0;
  padding:12px 6px;border:1px solid #8884;border-radius:10px;background:#8881;text-align:center}
.dash-system-metric dt{font-size:.84rem;font-weight:600;line-height:1.2}
.dash-system-metric dd{margin:0;font-variant-numeric:tabular-nums}
.dash-system-metric .dash-system-detail{font-size:.72rem;line-height:1.25;opacity:.82;overflow-wrap:anywhere}
.dash-system-metric .dash-system-ring{order:-1;isolation:isolate;position:relative;display:grid;place-items:center;
  width:min(100%,78px);aspect-ratio:1;margin-bottom:4px;font-size:1rem;font-weight:650;line-height:1}
.dash-system-ring::before{content:"";position:absolute;inset:0;border-radius:50%;z-index:-1;
  background:conic-gradient(var(--dash-ring-color,#2da66a) var(--dash-ring-progress,0%),#8884 0);
  mask:radial-gradient(farthest-side,transparent calc(100% - 6px),#000 calc(100% - 5px))}
.dash-system-ring[data-level=green]{--dash-ring-color:#2da66a}
.dash-system-ring[data-level=yellow]{--dash-ring-color:#c99a12}
.dash-system-ring[data-level=orange]{--dash-ring-color:#ed782e}
.dash-system-ring[data-level=red]{--dash-ring-color:#df484d}
.dash-system-summary{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:8px 0 0}
.dash-system-summary>div{padding:8px 10px;border:1px solid #8884;border-radius:10px}
.dash-system-summary dt{font-size:.78rem;line-height:1.2}
.dash-system-summary dd{margin:3px 0 0;font-weight:650;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
@media(prefers-reduced-motion:no-preference){
  .dash-system-ring{transition:--dash-ring-progress 600ms ease-out,--dash-ring-color 450ms ease}
}
@media(forced-colors:active){.dash-system-ring{border:2px solid CanvasText;border-radius:50%}}
.dash-feed{display:grid;gap:10px;min-width:0;font-size:.93rem}
.dash-feed [hidden]{display:none}
.dash-feed form:not([hidden]){display:flex;flex-wrap:wrap;align-items:end;gap:8px}
.dash-feed label{display:grid;gap:6px;flex:1 1 210px;min-width:0;font-weight:500}
.dash-feed input{box-sizing:border-box;width:100%;min-width:0;height:40px;padding:0 12px;
  font:inherit;color:inherit;background:transparent;border:1px solid #8889;border-radius:8px}
.dash-feed :is(input,button,a):focus-visible{outline:2px solid var(--ops-accent);outline-offset:2px}
.dash-feed button{cursor:pointer;font:inherit}
.dash-feed .mg-filled-button{min-height:40px;padding:0 16px;border-radius:20px}
.dash-widget[data-widget-type=rss] .dash-widget-title{flex:1;gap:8px}
.dash-widget[data-widget-type=rss] h2{flex:1;min-width:0}
.dash-widget [data-feed-refresh]{flex:none;cursor:pointer}
.dash-feed [role=status]{padding:8px;line-height:1.45;overflow-wrap:anywhere}
.dash-feed :is(ul,[role=status]):empty{display:none}
.dash-feed ul{list-style:none;margin:0;padding:0;max-height:22rem;overflow:auto}
.dash-feed li{line-height:1.45;overflow-wrap:anywhere}
.dash-feed li+li{border-top:1px solid #8884}
.dash-feed li>a,.dash-feed li>span{display:block;padding:10px 8px;color:inherit;text-decoration:none}
.dash-feed li>a:hover{background:#8882;text-decoration:underline}
.dash-feed li>a:focus-visible{outline-offset:-2px}
.dash-quick-add{margin-top:8px}
.dash-dialog.mg-modal{box-sizing:border-box;width:min(520px,calc(100vw - 40px));max-height:calc(100dvh - 40px);
  border:0;padding:0;color:inherit;font-family:var(--ops-ui-font, Tahoma,sans-serif)}
.dash-dialog::backdrop{background:rgba(0,0,0,.55)}
.dash-dialog .mg-modal-body,.dash-action-fields{display:grid;gap:10px}
.dash-dialog fieldset{border:0;margin:0;padding:0;min-width:0}
.dash-dialog fieldset:disabled{opacity:.55}
.dash-dialog legend{margin-bottom:6px;font-weight:500}
.dash-dialog .dash-radio{display:flex;align-items:center;gap:8px;min-height:30px;font-size:14px}
.dash-dialog input[type=radio]{accent-color:var(--ops-accent)}
.dash-dialog .info-row{gap:12px}
.dash-dialog .switch,.dash-dialog .md-checkmark{flex-shrink:0}
.dash-dialog :is(.switch input:focus-visible + .slider,.md-checkbox-container input:focus-visible + .md-checkmark){
  outline:2px solid var(--ops-accent);outline-offset:3px}
.dash-dialog .dash-text-field{display:grid;gap:6px;font-size:14px}
.dash-dialog .mg-modal-actions :disabled{opacity:.55}
.dash-choice-list{display:grid;gap:4px;max-height:180px;overflow:auto}
.dash-choice-list label{padding:4px}
.dash-group-dropdown{border:1px solid #8888;border-radius:6px}
.dash-group-dropdown summary{padding:8px;cursor:pointer}
.dash-group-dropdown .dash-choice-list{padding:0 8px 8px}
.dash-action-type{justify-self:start;background:#8882;padding-inline:12px}
.dash-pins{list-style:none;padding:0;margin:0;display:grid;gap:10px;
  grid-template-columns:repeat(auto-fit,minmax(min(100%,175px),1fr))}
.dash-action-box{display:flex;align-items:center;box-sizing:border-box;min-width:0;height:64px;
  border-radius:6px;background:var(--tile-color,var(--ops-accent,#2e5fa0));color:var(--tile-text,#fff);
  box-shadow:0 2px 4px #0004;transition:box-shadow 150ms ease}
.dash-action-box:hover,.dash-action-box:focus-within{box-shadow:0 4px 9px #0006}
.dash-action-box:has(.dash-tile:hover){background-image:linear-gradient(#0002,#0002)}
.dash-action-box form,.dash-action-box a{flex:1;min-width:0;height:100%}
.dash-action-box .dash-tile{position:relative;isolation:isolate;overflow:hidden;display:flex;align-items:center;gap:8px;
  box-sizing:border-box;width:100%;height:100%;padding:8px 10px;border:0;border-radius:6px;
  background:transparent;color:inherit;font:inherit;font-weight:600;text-align:left;text-decoration:none;cursor:pointer}
.dash-action-box .dash-tile:hover,.dash-action-box .dash-tile:focus-visible{background:transparent;color:inherit;text-decoration:none}
.dash-tile-label{min-width:0;overflow:hidden;overflow-wrap:anywhere;display:-webkit-box;
  -webkit-box-orient:vertical;-webkit-line-clamp:2;line-height:1.2}
.dash-action-tools{display:flex;align-items:center;flex:none;padding-right:4px}
.dash-action-tools .dash-icon-button{min-width:28px;min-height:36px;padding:4px}
.dash-action-tools .dash-icon-button:hover{background:#0003}
.dash-tile img{width:26px;height:26px;object-fit:contain;flex:none}
.dash-tile-ripple{position:absolute;border-radius:50%;background:currentColor;pointer-events:none;
  opacity:0;transform:translate(-50%,-50%) scale(0);animation:dash-tile-ripple 360ms ease-out}
@keyframes dash-tile-ripple{0%{opacity:.28}100%{opacity:0;transform:translate(-50%,-50%) scale(1)}}
@media(prefers-reduced-motion:reduce){.dash-action-box{transition:none}.dash-tile-ripple{display:none}}
.dash-clock{display:grid;justify-items:center;gap:10px;text-align:center}
.dash-widget[data-compact-clock=true] .dash-clock{gap:3px}
.dash-widget[data-compact-clock=true] .dash-clock [data-clock-time]{line-height:1.1}
.dash-widget[data-compact-clock=true] .dash-widget-header{margin-bottom:4px}
.dash-widget[data-compact-clock=true] .dash-widget-resize{cursor:ew-resize}
.dash-widgets[data-editing=true] .dash-widget[data-compact-clock=true]{padding-bottom:14px}
.dash-widget[data-compact-clock=true] [data-clock-date]{overflow-wrap:anywhere}
.dash-clock [data-clock-time]{font-size:clamp(1.5rem,4vw,2.6rem);font-weight:550;font-variant-numeric:tabular-nums}
.dash-clock[data-mode=analog] [data-clock-time]{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.dash-clock-face{width:min(100%,150px);aspect-ratio:1;box-sizing:border-box;border:2px solid #8886;border-radius:50%;
  position:relative;background:#8881}
.dash-clock-numeral{position:absolute;transform:translate(-50%,-50%);font-size:.85rem;font-weight:600}
.dash-clock-hand{position:absolute;bottom:50%;left:50%;width:3px;height:39%;margin-left:-1.5px;background:currentColor;
  border-radius:4px;transform-origin:bottom center}
.dash-clock-hand[data-hour]{height:27%;width:4px;margin-left:-2px}
.dash-clock-hand[data-second]{height:42%;width:1.5px;margin-left:-.75px;background:var(--ops-accent,#4889db)}
.dash-clock-face::after{content:"";position:absolute;top:50%;left:50%;width:7px;height:7px;
  transform:translate(-50%,-50%);border-radius:50%;background:currentColor}
.dash-clock-calendar{width:min(100%,300px);table-layout:fixed;border:1px solid #8885;border-radius:14px;
  border-spacing:0;background:#8881;font-variant-numeric:tabular-nums;font-size:.88rem}
.dash-clock-calendar caption{font-size:1rem;font-weight:600;padding:0 4px 8px}
.dash-clock-calendar th,.dash-clock-calendar td{height:30px;padding:2px 0;text-align:center}
.dash-clock-calendar th{font-size:.76rem;color:inherit;opacity:.75}
.dash-clock-calendar [aria-current=date]{display:inline-grid;place-items:center;width:min(100%,28px);aspect-ratio:1;
  border-radius:50%;background:var(--ops-accent,#2e5fa0);color:#fff;font-weight:700}
.dash-widget[data-widget-type=clock] .dash-widget-header{justify-content:flex-end}
.dash-plugin-content{overflow-wrap:anywhere}
.dash-plugin-content p{margin:0 0 8px;white-space:pre-line}
.dash-plugin-content p:last-child{margin-bottom:0}
.dash-plugin-content .overview-summary-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,140px),1fr));gap:8px;margin-bottom:8px}
.dash-plugin-content .overview-summary-item{min-width:0;border:1px solid #8885;border-radius:8px;padding:10px}
.dash-plugin-content .overview-summary-item strong{display:block;font-size:1.4em;font-weight:500}
.dash-plugin-content .overview-summary-label,.dash-plugin-content .overview-summary-detail{display:block;font-size:.9em;opacity:.8}
.dash-toolbar[hidden],.dash-toolbar [hidden],.dash-widgets [hidden],#dash-messages:empty{display:none}
@media(max-width:767px){
  .dash-widget{grid-column:1 / -1}
  .dash-system-metrics{grid-template-columns:repeat(auto-fit,minmax(min(100%,82px),1fr))}
  .dash-widget-resize{cursor:ns-resize}
  .dash-widget[data-compact-clock=true] .dash-widget-resize{display:none}
}
"""


SYSTEM_STATUS_TEMPLATE = f"""<template data-widget-type="{DASHBOARD_SYSTEM_STATUS_WIDGET}" data-widget-title="System Status">
    <div data-system-readings hidden>
        <dl class="dash-system-metrics">
            <div class="dash-system-metric">
                <dt>CPU</dt><dd class="dash-system-ring" data-system-ring="cpu"></dd>
            </div>
            <div class="dash-system-metric">
                <dt>Memory</dt><dd class="dash-system-ring" data-system-ring="memory"></dd>
                <dd class="dash-system-detail" data-system-detail="memory"></dd>
            </div>
            <div class="dash-system-metric">
                <dt>Storage</dt><dd class="dash-system-ring" data-system-ring="storage"></dd>
                <dd class="dash-system-detail" data-system-detail="storage"></dd>
            </div>
        </dl>
        <dl class="dash-system-summary">
            <div><dt>Active broadcasts</dt><dd data-system-broadcasts></dd></div>
            <div><dt>Uptime</dt><dd data-system-uptime></dd></div>
        </dl>
    </div>
</template>"""


def widgets_html(user):
    if not user:
        return "", ""
    from srv.web.pages.dashboard import _icon_data_uri, _text_color_for
    from srv.web.plugin_views import dashboard_widget_templates

    try:
        plugin_templates = dashboard_widget_templates(user)
    except Exception:
        current_app.logger.exception("Could not load dashboard plugin widgets")
        plugin_templates = ""

    rows = []
    if can_send_messages(user):
        rows = filter_message_rows_for_user(
            user, query_all("SELECT messageid, name, color, icon FROM messages ORDER BY name, messageid")
        )
    options = []
    for row in rows:
        message_id = row["messageid"]
        label = h(row.get("name") or message_id)
        send_url = "/messages/send?" + urlencode({"msgid": message_id, "returnto": "/dashboard"})
        color = normalize_color(row["color"]) if row.get("color") else ""
        text_color = _text_color_for(color) if color else ""
        icon = _icon_data_uri(asset_filename(row.get("icon")))
        options.append(
            f'<option value="{h(message_id)}" '
            f'data-name="{label}" data-send-url="{h(send_url)}" data-color="{h(color)}" '
            f'data-text-color="{h(text_color)}" data-icon="{h(icon)}">{label}</option>'
        )
    picker = ""
    if options:
        groups = "".join(
            f'<label class="md-checkbox-container"><input type="checkbox" name="groups" value="{h(group["id"])}"><span class="md-checkmark" aria-hidden="true"></span><span>{h(group["name"])}</span></label>'
            for group in recipient_groups(user)
        )
        group_picker = f"""<details class="dash-group-dropdown">
            <summary>Recipient groups <span data-group-count></span></summary>
            <div class="dash-choice-list">{groups}</div>
        </details>""" if groups else "<p>No recipient groups are available.</p>"
        picker = f"""<button type="button" class="dash-icon-button dash-quick-add" data-show-editor hidden>
            <span><i class="fa-solid fa-plus" aria-hidden="true"></i> Add action</span>
        </button>
        <dialog class="dash-dialog mg-modal small" data-editor aria-label="Quick action">
            <header class="mg-modal-header"><h3 data-editor-title>Add action</h3></header>
            <form method="dialog">
                <div class="mg-modal-body login-settings">
                    <button type="button" class="dash-icon-button dash-action-type" data-action-type hidden>
                        <span><i class="fa-solid fa-paper-plane" aria-hidden="true"></i> Send a message</span>
                    </button>
                    <div class="dash-action-fields" data-action-fields hidden>
                        <label class="dash-text-field">Message
                            <select name="message" required><option value="">Select a message</option>{''.join(options)}</select>
                        </label>
                        <fieldset>
                            <legend>Recipients</legend>
                            <label class="dash-radio info-label"><input type="radio" name="recipient_mode" value="ask" checked> Ask for recipients when triggered</label>
                            <label class="dash-radio info-label"><input type="radio" name="recipient_mode" value="selected"> Send to selected recipients</label>
                        </fieldset>
                        <div data-recipient-groups hidden>{group_picker}</div>
                        <label class="dash-text-field">Button text
                            <input type="text" name="label" maxlength="100">
                        </label>
                    </div>
                </div>
                <div class="mg-modal-actions">
                    <button type="button" class="mg-text-button" data-cancel-pin>Cancel</button>
                    <button type="submit" class="mg-filled-button" data-pin hidden>Save</button>
                </div>
            </form>
        </dialog>"""
    toolbar = """<div class="dash-toolbar" id="dash-toolbar" hidden>
    <div class="dash-edit-tools" id="dash-edit-tools" hidden>
        <button type="button" class="dash-icon-button" id="dash-add" aria-label="Add widget" title="Add widget"
                aria-controls="dash-widget-picker" aria-expanded="false"><i class="fa-solid fa-plus" aria-hidden="true"></i></button>
        <div class="dash-widget-picker" id="dash-widget-picker" hidden></div>
    </div>
    <button type="button" class="dash-icon-button" id="dash-edit" aria-label="Edit dashboard" title="Edit dashboard"
            aria-controls="dash-widget-grid" aria-pressed="false"><i class="fa-solid fa-pencil" aria-hidden="true"></i></button>
</div>"""
    date_choices = "".join(
        f'<option value="{h(key)}">{h(label)}</option>'
        for key, label in DATE_FORMATS
    )
    csrf = session.setdefault("dashboard_layout_csrf", secrets.token_urlsafe(32))
    return toolbar, f"""<div class="dash-widgets" id="dash-widget-grid" data-user="{h(user.get('id'))}" data-layout-csrf="{h(csrf)}"></div>
<p id="dash-widget-status" role="status" hidden></p>
<template id="dash-widget-frame">
    <section class="dash-widget">
        <header class="dash-widget-header">
            <div class="dash-widget-title">
                <h2></h2>
                <button type="button" class="dash-icon-button" data-rename-widget hidden aria-label="Edit widget title" title="Edit widget title">
                    <i class="fa-solid fa-pencil" aria-hidden="true"></i>
                </button>
            </div>
            <div class="dash-widget-tools" hidden>
                <button type="button" class="dash-icon-button" data-clock-settings hidden aria-label="Clock settings" title="Clock settings">
                    <i class="fa-solid fa-gear" aria-hidden="true"></i>
                </button>
                <button type="button" class="dash-icon-button" data-move aria-label="Move widget"
                        title="Drag or use the arrow keys to move"><i class="fa-solid fa-arrows-up-down-left-right" aria-hidden="true"></i></button>
                <button type="button" class="dash-icon-button" data-remove aria-label="Remove widget"
                        title="Remove widget"><i class="fa-solid fa-trash" aria-hidden="true"></i></button>
            </div>
        </header>
        <div class="dash-widget-body"><div class="dash-widget-content"></div></div>
        <dialog class="dash-dialog mg-modal small" data-title-dialog aria-label="Edit widget title">
            <header class="mg-modal-header"><h3>Edit widget title</h3></header>
            <form method="dialog">
                <div class="mg-modal-body login-settings">
                    <label class="dash-text-field">Widget title <input type="text" name="title" maxlength="80" autofocus placeholder="Leave blank to hide the title"></label>
                </div>
                <div class="mg-modal-actions">
                    <button type="button" class="mg-text-button" data-cancel-title>Cancel</button>
                    <button type="submit" class="mg-filled-button">Save</button>
                </div>
            </form>
        </dialog>
        <button type="button" class="dash-icon-button dash-widget-resize" data-resize hidden aria-label="Resize widget"
                title="Drag or use the arrow keys to resize"><i class="fa-solid fa-up-right-and-down-left-from-center" aria-hidden="true"></i></button>
    </section>
</template>
<template data-widget-type="messages" data-widget-title="Quick Actions">
    {picker}
    <ul class="dash-pins"></ul>
</template>
<template data-widget-type="rss" data-widget-title="RSS Feed">
    <div class="dash-feed">
    <form data-feed-form>
        <label class="dash-text-field">Feed URL
            <input type="url" required maxlength="2048" placeholder="https://example.org/feed.xml">
        </label>
        <button class="mg-filled-button" type="submit">Save feed</button>
    </form>
    <button class="dash-icon-button" type="button" data-feed-refresh hidden aria-label="Refresh feed" title="Refresh feed">
        <i class="fa-solid fa-arrows-rotate" aria-hidden="true"></i>
    </button>
    <span role="status" data-feed-status></span>
    <ul data-headlines></ul>
    </div>
</template>
<template data-widget-type="clock" data-widget-title="Clock">
    <div class="dash-clock" data-clock-display>
        <time data-clock-time hidden></time>
        <div class="dash-clock-face" data-clock-face aria-hidden="true" hidden>
            <span class="dash-clock-numeral" style="left:50%;top:12%">12</span>
            <span class="dash-clock-numeral" style="left:88%;top:50%">3</span>
            <span class="dash-clock-numeral" style="left:50%;top:88%">6</span>
            <span class="dash-clock-numeral" style="left:12%;top:50%">9</span>
            <span class="dash-clock-hand" data-hour></span>
            <span class="dash-clock-hand" data-minute></span>
            <span class="dash-clock-hand" data-second></span>
        </div>
        <time data-clock-date hidden></time>
        <table class="dash-clock-calendar" data-clock-calendar hidden>
            <caption></caption>
            <thead><tr></tr></thead>
            <tbody></tbody>
        </table>
        <span data-clock-status role="status">Syncing with the server…</span>
    </div>
    <dialog class="dash-dialog mg-modal small" data-clock-dialog aria-label="Clock settings">
        <header class="mg-modal-header"><h3>Clock settings</h3></header>
        <form method="dialog">
            <div class="mg-modal-body login-settings">
                <div class="info-row"><span class="info-label">Clock</span><label class="switch"><input type="checkbox" role="switch" name="show_clock" aria-label="Clock"><span class="slider" aria-hidden="true"></span></label></div>
                <fieldset data-clock-options>
                    <legend>Clock display</legend>
                    <label class="dash-radio info-label"><input type="radio" name="clock_mode" value="digital"> Digital</label>
                    <label class="dash-radio info-label"><input type="radio" name="clock_mode" value="analog"> Analog</label>
                    <div class="info-row"><span class="info-label">Show seconds</span><label class="switch"><input type="checkbox" role="switch" name="show_seconds" aria-label="Show seconds"><span class="slider" aria-hidden="true"></span></label></div>
                </fieldset>
                <div class="info-row"><span class="info-label">Date</span><label class="switch"><input type="checkbox" role="switch" name="show_date" aria-label="Date"><span class="slider" aria-hidden="true"></span></label></div>
                <fieldset data-date-options>
                    <label class="dash-text-field">Date format
                        <select name="date_format">{date_choices}</select>
                    </label>
                </fieldset>
            </div>
            <div class="mg-modal-actions">
                <button type="button" class="mg-text-button" data-cancel-clock>Cancel</button>
                <button type="submit" class="mg-filled-button">Save</button>
            </div>
        </form>
    </dialog>
</template>
{SYSTEM_STATUS_TEMPLATE if is_admin_user(user) else ''}
{plugin_templates}
<script defer src="/assets/dashboard-widgets.js?v=20"></script>"""
