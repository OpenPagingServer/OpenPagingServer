import inspect
import json
import re
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from broadcasts import (
    MESSAGE_IMAGE_HEIGHT,
    MESSAGE_IMAGE_WIDTH,
    raster_image_metadata,
    message_expiration_state,
    parse_vendor_specific,
    public_message_values,
    safe_module_key,
    serialize_message_expiration,
    serialize_vendor_specific,
)
from srv.web.app import (
    ASSET_DIR,
    REVEAL_PICKER_PREVIEW,
    asset_filename,
    asset_inline_image_data_url,
    asset_path,
    current_user,
    h,
    low_data_mode_enabled,
    media_preview_html,
    user_can_access_asset,
    visible_asset_paths_for_user,
)
from tts import (
    SILENCE_UNITS,
    available_tts_voices,
    decode_silence_token,
    decode_tts_token,
    join_audio_entries,
    silence_duration,
    split_audio_entries,
    tts_preview_text,
    tts_voice_id_for_payload,
)


from srv.web.font_support import normalize_message_font

MARKDOWN_STYLESHEET = '<link rel="stylesheet" href="/assets/message-markdown.css">'
MARKDOWN_ASSETS = MARKDOWN_STYLESHEET + '\n<script defer src="/assets/message-markdown.js"></script>'


def long_message_editor_html(value, *, maxlength=None, field_id="longmessage", placeholder=""):
    markdown = escape("" if value is None else str(value))
    length_limit = f' maxlength="{maxlength}"' if type(maxlength) is int and maxlength > 0 else ""
    return (
        f'<textarea name="{h(field_id)}" id="{h(field_id)}" data-markdown-editor '
        f'class="form-control textarea-long" rows="7" wrap="soft" placeholder="{h(placeholder)}"{length_limit}>\n{markdown}</textarea>'
    )


MESSAGE_ICON_MAX_DIMENSION = 1080


MESSAGE_FORM_STYLE = r"""
#publicMessageFields .message-markdown-visual:not([hidden]) .ProseMirror:has(> p:only-child > br.ProseMirror-trailingBreak:only-child)::before {
    content: "Inherit from main"; color: #757575; pointer-events: none; position: absolute;
}
#publicAudioBlockList .audio-block-empty:not([hidden]) { display: block; }

body, html { margin:0; padding:0; font-family:var(--ops-ui-font, "Tahoma",sans-serif); font-weight:300; background-color:#FFF; height:100%; overflow:hidden; }
#sidebar { width:220px; background-color:var(--ops-accent); color:#FFF; height:100vh; position:fixed; top:0; left:0; display:flex; flex-direction:column; box-shadow:2px 0 8px rgba(0,0,0,0.2); transition:transform 0s; z-index:1200; }
@media (max-width:767px){ #sidebar{ transform:translateX(-100%); } #sidebar.open{ transform:translateX(0); } }
#sidebar h2 { text-align:center; padding:20px 0; margin:0; font-weight:500; background-color:var(--ops-accent-hover); font-size:1.2em; color:#FFF; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#FFF; padding:12px 20px; display:block; border-bottom:1px solid rgba(255,255,255,0.1); text-decoration:none; transition:background 0s; font-size:0.9em; text-align:left; box-sizing:border-box; }
#sidebar a i,.logout-btn i,.logout-btn-mobile i,.admin-only i { margin-right:8px; width:20px; }
#sidebar a:hover,#sidebar a.active{ background-color:var(--ops-accent-hover); }
.logout-btn{ background-color:#C62828; border:none; cursor:pointer; margin-top:auto; transition:background-color 0s; }
.logout-btn-mobile{ background-color:#C62828; border:none; cursor:pointer; transition:background-color 0s; display:none; }
@media(max-width:767px){ .logout-btn{ display:none; } .logout-btn-mobile{ display:block; } }
#mobile-header{ display:flex; background-color:var(--ops-accent-hover); color:#FFF; padding:calc(12px + env(safe-area-inset-top)) 16px 12px 16px; align-items:center; justify-content:space-between; position:fixed; top:0; left:0; right:0; z-index:1100; }
#mobile-header h2{ margin:0; font-size:1.1em; font-weight:400; color:#FFF; }
#mobile-header .hamburger{ font-size:1.5em; cursor:pointer; }
#overlay{ display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.3); z-index:900; }
#overlay.active{ display:block; }
#content{ margin-left:220px; padding:20px; height:100vh; overflow-y:auto; width:calc(100% - 220px); box-sizing:border-box; transition:margin-left 0s; }
@media(max-width:767px){ #content{ margin-left:0; width:100%; padding-top:70px; } }
#content h1{ font-weight:400; }
.info-card{ background:#FFF; padding:14px; border:1px solid #EEE; border-radius:8px; box-shadow:0 2px 4px rgba(0,0,0,0.1); margin-bottom:14px; }
@media(min-width:768px){ #mobile-header{ display:none; } }
.header-actions { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
.btn-primary { background:var(--ops-accent); color:#FFF; border:none; padding:10px 16px; border-radius:6px; font-size:14px; cursor:pointer; text-decoration:none; display:inline-flex; align-items:center; box-sizing:border-box; }
.btn-primary:hover { background:var(--ops-accent-hover); }
.btn-primary:disabled,.btn-primary:disabled:hover { background:#DADCE0; color:#5F6368; cursor:not-allowed; }
.form-group { margin-bottom: 18px; padding-bottom: 12px; border-bottom: 1px solid #F0F0F0; }
.form-group:last-child { border-bottom: none; margin-bottom: 0; padding-bottom: 0; }
.form-group.message-no-divider { border-bottom: 0; padding-bottom: 0; }
.message-main-section,
.message-public-section {
    --message-divider: #F0F0F0;
    border-bottom: 1px solid var(--message-divider);
    margin-bottom: 18px;
    padding-bottom: 12px;
}
:is(.message-main-section, .public-message-fields) > .form-group { border-bottom: 0; }
:is(.message-main-section, .public-message-fields) > .form-group:not(:last-child)::after {
    content: "";
    display: block;
    inline-size: min(64px, 100%);
    border-bottom: 1px solid var(--message-divider);
    margin-top: 12px;
}
:is(.message-main-section, .public-message-fields) > .form-group:not(:last-child) { padding-bottom: 0; }
@media (prefers-color-scheme: dark) {
    .message-main-section, .message-public-section { --message-divider: #333; }
}
.public-message-fields { border: 0; margin: 0; min-inline-size: 0; padding: 12px 0 0; }
.message-recipient-names { display: grid; gap: 12px; max-height: 250px; overflow-y: auto; margin-top: 10px; }
.form-group .main-label { display: block; margin-bottom: 4px; font-weight: 500; font-size: 1.1em; }
.form-control { width: 100%; padding: 10px; border: 1px solid #DDD; border-radius: 4px; box-sizing: border-box; background: #FFF; color: #000; font-family: inherit; }
#shortmessage { font-family: var(--message-preview-font, inherit); }
.form-control.textarea-long { min-height: 140px; resize: vertical; white-space: pre-wrap; }
.help-text { font-size: 0.9em; color: #666; margin-top: 0; margin-bottom: 8px; line-height: 1.4; }
.form-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:12px;}
.checkbox-row{display:flex;flex-direction:column;gap:4px;}
.radio-group label { display: block; margin-bottom: 8px; font-weight: normal; cursor: pointer; }
.radio-group input[type="radio"] { margin-right: 8px; }
.md-radio-group{display:flex;flex-direction:column;gap:10px;}
.md-radio-option{display:flex;align-items:center;gap:12px;cursor:pointer;font-weight:400;color:#202124;user-select:none;}
.md-radio-option input{position:absolute;opacity:0;pointer-events:none;}
.md-radio-indicator{width:20px;height:20px;border:2px solid #5f6368;border-radius:50%;position:relative;box-sizing:border-box;flex:0 0 auto;transition:border-color 0.2s, box-shadow 0.2s;}
.md-radio-indicator:after{content:"";position:absolute;top:50%;left:50%;width:10px;height:10px;border-radius:50%;background:var(--ops-accent);transform:translate(-50%,-50%) scale(0);transition:transform 0.2s;}
.md-radio-option input:checked + .md-radio-indicator{border-color:var(--ops-accent);}
.md-radio-option input:checked + .md-radio-indicator:after{transform:translate(-50%,-50%) scale(1);}
.md-radio-option:hover .md-radio-indicator{border-color:#202124;}
.md-radio-text{display:flex;align-items:center;min-width:0;}
.color-picker-container { display: flex; align-items: center; gap: 12px; }
.public-color-group .color-picker-container { display: none; }
.public-color-group:has(#publicColorCustom:checked) .color-picker-container { display: flex; margin-top: 12px; }
.public-color-group .md-radio-option input {
    position: static;
    appearance: none;
    opacity: 1;
    pointer-events: auto;
    inline-size: 20px;
    block-size: 20px;
    flex: 0 0 20px;
    margin: 0;
    border: 2px solid #86888B;
    border-radius: 50%;
    cursor: pointer;
}
.public-color-group .md-radio-option input:checked {
    border-color: var(--ops-accent);
    background: radial-gradient(circle, var(--ops-accent) 0 5px, transparent 5.5px);
}
.public-color-group .md-radio-option input:focus-visible { outline: 2px solid var(--ops-accent); outline-offset: 3px; }
.message-color-popover {
    position: fixed;
    inset: auto;
    margin: 0;
    padding: 12px;
    border: 1px solid #8A8A8A;
    border-radius: 8px;
    color-scheme: light dark;
    background: Canvas;
    color: CanvasText;
    box-shadow: 0 4px 12px #0003;
}
.message-color-popover .form-control { margin-bottom: 8px; }
.message-color-channels { display: grid; gap: 6px; }
.message-color-channels label { display: grid; grid-template-columns: 3em 9em; align-items: center; gap: 8px; }
.message-color-channels input { accent-color: var(--ops-accent); min-width: 0; }
.color-picker-input { height: 42px; width: 42px; padding: 0; border: 1px solid #DDD; border-radius: 4px; cursor: pointer; background: none; }
.transfer-list-container { display: flex; gap: 12px; align-items: stretch; height: 300px; margin-top: 8px; }
.tl-panel { flex: 1; display: flex; flex-direction: column; border: 1px solid #DDD; border-radius: 4px; background: #FFF; overflow: hidden; }
.tl-panel input.tl-search { border: none; border-bottom: 1px solid #DDD; border-radius: 0; padding: 10px; font-family: inherit; width: 100%; box-sizing: border-box; outline: none; }
.tl-header { background: #F5F5F5; padding: 8px 10px; font-weight: 500; border-bottom: 1px solid #DDD; font-size: 0.9em; }
.tl-list { flex: 1; overflow-y: auto; padding: 5px; min-height: 50px; }
.tl-item { padding: 8px 10px; margin-bottom: 4px; background: #FAFAFA; border: 1px solid #EEE; cursor: pointer; user-select: none; border-radius: 3px; font-size: 0.95em; }
.tl-item:hover { background: #F0F0F0; }
.tl-item.selected { background: var(--ops-accent); color: #FFF; border-color: var(--ops-accent-hover); }
.tl-item.dragging { opacity: 0.5; }
.tl-controls { display: flex; flex-direction: column; justify-content: center; gap: 8px; }
.tl-controls .btn-primary { width: 40px; height: 40px; justify-content: center; padding: 0; font-size: 16px; }
.audio-block-header{display:flex;align-items:center;justify-content:flex-start;gap:12px;}
.audio-block-header-actions{display:flex;align-items:center;gap:6px;flex:0 0 auto;}
.audio-block-header-button{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;border:none;border-radius:4px;background:transparent;color:#5F6368;cursor:pointer;font:inherit;padding:0;}
.audio-block-header-button:hover{background:transparent;color:#202124;}
.audio-block-header-button:disabled{opacity:0.55;cursor:not-allowed;}
.audio-block-list{display:block;}
.audio-block-empty{display:none;}
.audio-block-item{display:flex;align-items:center;gap:10px;padding:8px 10px;margin-bottom:4px;background:#FAFAFA;border:1px solid #EEE;border-radius:3px;}
.audio-block-item.dragging{opacity:0.5;}
.audio-block-grip{width:18px;display:flex;align-items:center;justify-content:center;color:#777;cursor:grab;flex:0 0 auto;}
.audio-block-content{min-width:0;flex:1;}
.audio-silence-controls{display:flex;align-items:center;gap:6px;}
.audio-silence-controls .audio-block-label{flex-shrink:0;}
.audio-silence-controls .form-control{width:auto;min-width:0;height:calc(1em + 8px);padding:0 4px;font:inherit;}
.audio-silence-controls input.form-control{width:5em;}
.audio-block-label{display:block;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:0.95em;}
.audio-block-actions{display:flex;align-items:center;gap:4px;flex:0 0 auto;}
.audio-block-secondary,.audio-block-delete{border:1px solid #DADCE0;background:#FFF;color:#374151;border-radius:6px;padding:8px 11px;cursor:pointer;font:inherit;}
.audio-block-secondary:hover,.audio-block-delete:hover{background:#F9FAFB;}
.audio-block-secondary:disabled{opacity:0.55;cursor:not-allowed;}
.audio-block-row-button{border:none;background:transparent;color:#666;border-radius:4px;padding:4px 6px;cursor:pointer;font:inherit;line-height:1;}
.audio-block-row-button:hover{background:#F0F0F0;color:#202124;}
.audio-block-row-button:disabled{opacity:0.45;cursor:not-allowed;background:transparent;color:#999;}
.audio-block-delete{color:#B3261E;}
.audio-block-modal-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:1450;}
.audio-block-modal-backdrop.open{display:block;}
.audio-block-modal{display:none;position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);width:min(760px,calc(100vw - 32px));max-height:calc(100vh - 40px);overflow:hidden;background:#FFF;border-radius:18px;box-shadow:0 18px 50px rgba(0,0,0,0.28);z-index:1500;}
.audio-block-modal.open{display:flex;flex-direction:column;}
.audio-block-modal-header{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:18px 20px;border-bottom:1px solid #EEE;}
.audio-block-modal-header h2{margin:0;font-size:1.2em;font-weight:500;}
.audio-block-modal-close{border:none;background:transparent;color:#666;font-size:1.4em;cursor:pointer;line-height:1;padding:4px 6px;}
.audio-block-modal-close:hover{background:transparent;color:#111;}
.audio-block-modal-body{padding:18px 20px 20px;overflow-y:auto;}
.audio-block-modal-actions{display:flex;justify-content:flex-end;gap:10px;padding:16px 20px;border-top:1px solid #EEE;flex-wrap:wrap;}
.audio-block-modal-actions .btn-primary:disabled,.audio-block-modal-actions .btn-primary:disabled:hover{border:none;background:#DADCE0;color:#5F6368;opacity:1;}
.audio-block-status{display:none;margin-top:12px;padding:11px 12px;border-radius:10px;border:1px solid #DDE6F1;background:#FAFCFF;color:#1F2937;font-size:0.92em;}
.audio-block-status.open{display:block;}
.audio-block-status.error{border-color:#F6AEA9;background:#FCE8E6;color:#A50E0E;}
.audio-block-status.success{border-color:#CEEAD6;background:#E6F4EA;color:#137333;}
.audio-tts-preview-player{width:100%;margin-top:14px;}
.error { background:#FFEBEE; border:1px solid #EF9A9A; color:#B71C1C; padding:10px; border-radius:6px; margin-bottom:12px; }
.vendor-specific-card { border:1px solid #E0E0E0; border-radius:8px; background:#FAFAFA; padding:14px; }
.vendor-specific-card h2 { font-size:1.15em; font-weight:500; margin:0 0 12px; }
.vendor-module { border:1px solid #E6E6E6; border-radius:6px; background:#FFF; margin-bottom:10px; overflow:hidden; }
.vendor-module:last-child { margin-bottom:0; }
.vendor-module summary { cursor:pointer; padding:12px 14px; font-weight:500; list-style:none; display:flex; align-items:center; justify-content:space-between; gap:12px; }
.vendor-module summary::-webkit-details-marker { display:none; }
.vendor-module summary:after { content:"+"; color:#777; font-weight:700; }
.vendor-module[open] summary:after { content:"-"; }
.vendor-module-body { border-top:1px solid #EEE; padding:14px; }
.message-variable-wrap { position: relative; }
.message-variable-wrap .form-control { padding-right: 42px; }
.message-variable-badge { position: absolute; top: 12px; right: 10px; width: 24px; height: 24px; border: none; border-radius: 0; background: transparent; color: rgba(200, 101, 76, 0.78); font-size: 0.95em; font-weight: 400; font-family: "Times New Roman", serif; cursor: pointer; display: flex; align-items: center; justify-content: center; padding: 0; z-index:2; pointer-events:auto; }
.message-variable-badge:hover { background:transparent; color:var(--ops-accent-hover); }
.message-variable-wrap-short .message-variable-badge { top: 50%; right: 10px; transform: translateY(-50%); font-weight: 700; }
.message-variable-wrap-long .message-variable-badge { top: auto; bottom: 10px; right: 10px; transform: none; font-weight: 700; }
.message-variable-modal-backdrop { display: none; position: fixed; inset: 0; background: rgba(0, 0, 0, 0.45); z-index: 1600; }
.message-variable-modal-backdrop.open { display: block; }
.message-variable-modal { display: none; position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%); width: min(760px, calc(100vw - 32px)); max-height: calc(100vh - 40px); overflow-y: auto; background: #FFF; border-radius: 14px; box-shadow: 0 18px 50px rgba(0, 0, 0, 0.28); z-index: 1650; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }
.message-variable-modal.open { display: block; }
.message-variable-modal-header { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 18px 20px; border-bottom: 1px solid #EEE; }
.message-variable-modal-header h2 { margin: 0; font-size: 1.2em; font-weight: 500; }
.message-variable-modal-header-actions { display: flex; align-items: center; gap: 8px; }
.message-variable-modal-close, .message-variable-modal-back { border: none; background: transparent; color: #666; font-size: 1.4em; cursor: pointer; line-height: 1; padding: 4px 6px; }
.message-variable-modal-close:hover, .message-variable-modal-back:hover { background: transparent; color: #111; }
.message-variable-modal-back { display: none; font-size: 0.95em; font-weight: 600; }
.message-variable-modal-back.visible { display: inline-flex; align-items: center; }
.message-variable-modal-body { padding: 20px; }
.message-variable-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
.message-variable-choice { width: 100%; border: 1px solid #DDE6F1; border-radius: 12px; background: #F8FBFF; color: #0F3F77; padding: 18px 16px; text-align: left; font-size: 1em; font-weight: 600; cursor: pointer; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }
.message-variable-choice:hover { background: #EDF5FF; border-color: #BCD2EC; }
.message-variable-wizard { display: none; }
.message-variable-wizard.open { display: block; }
.message-variable-row { margin-bottom: 16px; }
.message-variable-row:last-child { margin-bottom: 0; }
.message-variable-row label { display: block; margin-bottom: 6px; font-weight: 500; }
.message-variable-row .hint { font-size: 0.9em; color: #666; margin-top: 6px; }
.message-variable-option-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
.message-variable-option { width: 100%; border: 1px solid #DDE6F1; border-radius: 12px; background: #FAFCFF; color: #1F2937; padding: 14px; text-align: left; cursor: pointer; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }
.message-variable-option:hover { background: #F0F7FF; border-color: #BCD2EC; }
.message-variable-option strong { display: block; font-size: 1em; font-weight: 600; margin-bottom: 4px; color: #0F3F77; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }
.message-variable-option span { display: block; font-size: 0.92em; color: #5B6470; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }
.message-variable-preview { display: block; margin-top: 8px; font-family: "Consolas", monospace; font-size: 0.88em; color: #334155; }
.message-variable-actions { display: flex; gap: 10px; margin-top: 16px; flex-wrap: wrap; }
.message-variable-secondary { background: #F3F4F6; color: #374151; border: 1px solid #D1D5DB; border-radius: 8px; padding: 9px 12px; cursor: pointer; }
.message-variable-secondary:hover { background: #E5E7EB; }
.message-variable-primary { background: var(--ops-accent); color: #FFF; border: none; border-radius: 8px; padding: 9px 14px; cursor: pointer; }
.message-variable-primary:hover { background: var(--ops-accent-hover); }
.message-variable-status { display: none; margin-top: 12px; font-size: 0.92em; color: #4B5563; }
.message-variable-status.open { display: block; }
.message-variable-test-result { display: none; margin-top: 14px; padding: 12px; border: 1px solid #DDE6F1; border-radius: 10px; background: #FAFCFF; color: #1F2937; white-space: pre-wrap; word-break: break-word; font-family: "Consolas", monospace; font-size: 0.9em; max-height: 220px; overflow-y: auto; }
.message-variable-test-result.open { display: block; }
.message-variable-modal button,
.message-variable-modal input,
.message-variable-modal textarea,
.message-variable-modal select {
    font-family: var(--ops-ui-font, "Tahoma", sans-serif);
}
.md-checkbox-container{display:flex;align-items:center;position:relative;cursor:pointer;font-size:14px;font-weight:500;color:#555;user-select:none;width:100%;padding:5px 0;gap:12px;}
.md-checkbox-container input{position:absolute;opacity:0;cursor:pointer;height:0;width:0;}
.md-checkmark{position:relative;display:inline-block;height:20px;width:20px;background:#fff;border:2px solid #5f6368;border-radius:2px;transition:all 0.2s;flex:0 0 auto;}
.md-checkbox-container:hover input ~ .md-checkmark{border-color:#202124;}
.md-checkbox-container input:checked ~ .md-checkmark{background:var(--ops-accent);border-color:var(--ops-accent);}
.md-checkmark:after{content:"";position:absolute;display:none;left:6px;top:2px;width:4px;height:10px;border:solid white;border-width:0 2px 2px 0;transform:rotate(45deg);}
.md-checkbox-container input:checked ~ .md-checkmark:after{display:block;}
.md-checkbox-container input:disabled ~ .md-checkmark{border-color:#dadce0;background:#f1f3f4;cursor:not-allowed;}
.md-checkbox-container input:disabled ~ .message-expiration-text{color:#9aa0a6;cursor:not-allowed;}
.message-expiration-list{display:flex;flex-direction:column;gap:8px;}
.message-expiration-text{display:flex;flex-direction:column;gap:2px;min-width:0;}
.message-expiration-title{font-weight:500;color:#202124;}
.message-expiration-note{font-size:0.88em;font-weight:400;color:#6b7280;}
.message-expiration-detail{margin:4px 0 0 32px;}
.message-expiration-inline{display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.message-expiration-inline input[type="number"]{width:110px;}
.message-expiration-panel{margin:8px 0 0 32px;padding:12px;border:1px solid #E0E0E0;border-radius:8px;background:#FAFAFA;max-height:260px;overflow-y:auto;}
.message-expiration-panel-disabled{opacity:0.6;}
.message-expiration-message-list{display:flex;flex-direction:column;gap:8px;}
.message-expiration-message-list .md-checkbox-container{padding:2px 0;}
.message-expiration-message-meta{font-size:0.82em;font-weight:400;color:#6b7280;}
.message-expiration-any-locked .md-checkmark{background:#d7dde3;border-color:#b0bec5;}
.message-expiration-any-locked .md-checkmark:after{display:block;border-color:#5f6368;}
.message-expiration-any-locked .message-expiration-text{color:#9aa0a6;}
.message-icon-selection{display:flex;flex-direction:column;align-items:flex-start;gap:12px;}
.message-icon-summary{display:flex;align-items:center;gap:14px;min-width:0;width:100%;flex:0 0 auto;}
.message-icon-preview{width:72px;height:72px;border-radius:14px;border:1px solid #E0E0E0;background:#F8FAFD;display:flex;align-items:center;justify-content:center;overflow:hidden;color:#5F6368;font-size:1.4em;flex:0 0 auto;}
.message-icon-preview img{width:100%;height:100%;object-fit:cover;}
.message-icon-text{min-width:0;}
.message-icon-name{font-weight:500;font-size:1em;word-break:break-word;}
.message-icon-meta{font-size:0.9em;color:#666;margin-top:4px;}
.message-icon-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.message-icon-clear{border:1px solid #DADCE0;background:#FFF;color:#374151;border-radius:8px;padding:9px 12px;cursor:pointer;font:inherit;}
.message-icon-clear:hover{background:#F9FAFB;}
.message-icon-clear:disabled{opacity:0.6;cursor:not-allowed;}
.message-icon-note{display:none;margin-top:12px;padding:12px 14px;border:1px solid #FFE08A;border-radius:10px;background:#FFF8E1;color:#8A5A00;}
.message-icon-note.open{display:block;}
.message-icon-picker-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:1450;}
.message-icon-picker-backdrop.open{display:block;}
.message-icon-picker-modal{display:none;position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);width:min(980px,calc(100vw - 32px));max-height:calc(100vh - 40px);overflow:hidden;background:#FFF;border-radius:18px;box-shadow:0 18px 50px rgba(0,0,0,0.28);z-index:1500;}
.message-icon-picker-modal.open{display:flex;flex-direction:column;}
.message-icon-picker-header{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:18px 20px;border-bottom:1px solid #EEE;}
.message-icon-picker-header h2{margin:0;font-size:1.2em;font-weight:500;}
.message-icon-picker-close{border:none;background:transparent;color:#666;font-size:1.4em;cursor:pointer;line-height:1;padding:4px 6px;}
.message-icon-picker-close:hover{background:transparent;color:#111;}
.message-icon-picker-body{padding:18px 20px 20px;overflow-y:auto;}
.message-icon-picker-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px;}
.message-icon-asset-card{border:1px solid #DADCE0;border-radius:16px;background:#FFF;padding:0;cursor:pointer;text-align:left;color:inherit;overflow:hidden;box-shadow:0 1px 2px rgba(60,64,67,.08);display:block;width:100%;appearance:none;-webkit-appearance:none;}
.message-icon-asset-card:hover{background:#FFF;border-color:#B6C8E1;box-shadow:0 4px 10px rgba(60,64,67,.12);}
.message-icon-asset-card.selected{border-color:var(--ops-accent);box-shadow:0 0 0 2px rgba(200,101,76,0.18);}
.message-icon-asset-card.unsupported{opacity:0.48;}
.message-icon-asset-card.unsupported:hover{background:#FFF;border-color:#DADCE0;box-shadow:0 1px 2px rgba(60,64,67,.08);}
.message-icon-asset-preview{height:132px;background:#F1F3F4;display:flex;align-items:center;justify-content:center;overflow:hidden;color:#5F6368;font-size:2em;}
.message-icon-asset-preview img{width:100%;height:100%;object-fit:cover;}
.message-icon-asset-info{padding:12px 14px 14px;}
.message-icon-asset-name{font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.message-icon-asset-meta{font-size:0.84em;color:#666;margin-top:4px;}
.message-icon-asset-status{font-size:0.83em;margin-top:8px;color:var(--ops-accent);}
.message-icon-asset-card.unsupported .message-icon-asset-status{color:#A50E0E;}
.message-icon-picker-empty{padding:28px;border:1px dashed #DADCE0;border-radius:16px;text-align:center;color:#5F6368;background:#F8FAFD;}
@media(max-width:767px){
    .message-icon-selection{align-items:flex-start;}
    .message-icon-summary{flex-basis:100%;}
    .message-icon-picker-modal{width:calc(100vw - 20px);max-height:calc(100vh - 20px);}
    .message-icon-picker-grid{grid-template-columns:repeat(2,minmax(0,1fr));}
}
@media(prefers-color-scheme:dark){
    body,html{ background-color:#121212; color:#E0E0E0; }
    #sidebar{ background-color:#424242; }
    #sidebar h2{ background-color:#303030; color:#FFF; }
    #sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#E0E0E0; }
    #sidebar a.active,#sidebar a:hover{ background-color:#505050; }
    #mobile-header{ background-color:#424242; }
    #content{ background-color:#121212; }
    .info-card{ border:1px solid #333; background-color:#1E1E1E; }
    .form-control { background: #333; border: 1px solid #444; color: #FFF; }
    .md-radio-option{color:#E0E0E0;}
    .md-radio-indicator{border-color:#9AA0A6;}
    .md-radio-option:hover .md-radio-indicator{border-color:#E8EAED;}
    .md-radio-option input:checked + .md-radio-indicator{border-color:var(--ops-accent);}
    .md-radio-indicator:after{background:var(--ops-accent);}
    .btn-primary { background:var(--ops-accent); color:#FFF; box-sizing:border-box; }
    .btn-primary:hover { background:var(--ops-accent-hover); }
    .btn-primary:disabled,.btn-primary:disabled:hover { background:#3A3A3A; color:#9AA0A6; }
    .form-group { border-bottom: 1px solid #333; }
    .help-text { color: #AAA; }
    .color-picker-input { border: 1px solid #555; }
    .tl-panel { border-color: #444; background: #222; }
    .tl-header { background: #2A2A2A; border-bottom-color: #444; color: #E0E0E0; }
    .tl-panel input.tl-search { background: #222; border-bottom-color: #444; color: #FFF; }
    .tl-item { background: #2A2A2A; border-color: #333; color: #E0E0E0; }
    .tl-item:hover { background: #333; }
    .tl-item.selected { background:var(--ops-accent); color:#FFF; border-color:var(--ops-accent-hover); }
    .audio-block-item,.audio-block-modal{background:#1E1E1E;border-color:#333;}
    .audio-block-grip{color:#BBB;}
    .audio-block-label{color:#E8EAED;}
    .audio-block-secondary,.audio-block-delete{background:#252525;border-color:#444;color:#E5E7EB;}
    .audio-block-secondary:hover,.audio-block-delete:hover{background:#303030;border-color:#555;}
    .audio-block-header-button{background:transparent;color:#BBB;}
    .audio-block-header-button:hover{background:transparent;color:#FFF;}
    .audio-block-row-button{color:#BBB;}
    .audio-block-row-button:hover{background:#333;color:#FFF;}
    .audio-block-modal-header,.audio-block-modal-actions{border-color:#333;}
    .audio-block-modal-close{color:#AAA;}
    .audio-block-modal-close:hover{background:transparent;color:#FFF;}
    .audio-block-modal-actions .btn-primary:disabled,.audio-block-modal-actions .btn-primary:disabled:hover{border:none;background:#3A3A3A;color:#9AA0A6;opacity:1;}
    .audio-block-status{background:#1A1A1A;border-color:#333;color:#E0E0E0;}
    .audio-block-status.error{background:#3B1515;border-color:#6D2A2A;color:#FFCDD2;}
    .audio-block-status.success{background:#14351A;border-color:#2E7D32;color:#C8E6C9;}
    .error { background:#3B1515; border-color:#6D2A2A; color:#FFCDD2; }
    .vendor-specific-card { background:#202020; border-color:#333; }
    .vendor-module { background:#252525; border-color:#3A3A3A; }
    .vendor-module-body { border-top-color:#333; }
    .vendor-module summary:after { color:#AAA; }
    .message-variable-badge { background:transparent; color:rgba(200,101,76,.82); }
    .message-variable-badge:hover { background:transparent; color:var(--ops-accent); }
    .message-variable-modal { background: #1E1E1E; }
    .message-variable-modal-header { border-bottom-color: #333; }
    .message-variable-modal-close, .message-variable-modal-back { color: #AAA; }
    .message-variable-modal-close:hover, .message-variable-modal-back:hover { background: transparent; color: #FFF; }
    .message-variable-choice { background: #252525; border-color: #3A3A3A; color: #E5E7EB; }
    .message-variable-choice:hover { background: #2E2E2E; border-color: #4A4A4A; }
    .message-variable-row .hint { color: #AAA; }
    .message-variable-option { background: #252525; border-color: #3A3A3A; color: #E5E7EB; }
    .message-variable-option:hover { background: #2E2E2E; border-color: #4A4A4A; }
    .message-variable-option strong { color:var(--ops-accent); }
    .message-variable-option span { color: #BFC6CF; }
    .message-variable-preview { color:#EBC9C0; }
    .message-variable-secondary { background: #303030; border-color: #444; color: #E5E7EB; }
    .message-variable-secondary:hover { background: #3A3A3A; }
    .message-variable-primary { background:var(--ops-accent); color:#FFF; }
    .message-variable-primary:hover { background:var(--ops-accent-hover); }
    .message-variable-status { color: #C7C7C7; }
    .message-variable-test-result { background: #1A1A1A; border-color: #333; color: #E0E0E0; }
    .md-checkbox-container{color:#BBB;}
    .md-checkmark{border-color:#9AA0A6;background:#1E1E1E;}
    .md-checkbox-container:hover input ~ .md-checkmark{border-color:#E8EAED;}
    .md-checkbox-container input:checked ~ .md-checkmark{background:var(--ops-accent);border-color:var(--ops-accent);}
    .md-checkmark:after{border-color:#1E1E1E;}
    .md-checkbox-container input:disabled ~ .md-checkmark{border-color:#5F6368;background:#3C4043;}
    .message-expiration-title{color:#E5E7EB;}
    .message-expiration-note,.message-expiration-message-meta{color:#9E9E9E;}
    .message-expiration-panel{background:#202020;border-color:#333;}
    .message-expiration-any-locked .md-checkmark{background:#4B5563;border-color:#6B7280;}
    .message-expiration-any-locked .md-checkmark:after{border-color:#E5E7EB;}
    .message-expiration-any-locked .message-expiration-text{color:#9E9E9E;}
    .message-icon-preview{background:#252525;border-color:#333;color:#BBB;}
    .message-icon-meta{color:#AAA;}
    .message-icon-clear{background:#252525;border-color:#444;color:#E5E7EB;}
    .message-icon-clear:hover{background:#303030;}
    .message-icon-note{background:#3A2B10;border-color:#6B4F12;color:#FFD54F;}
    .message-icon-picker-modal{background:#1E1E1E;}
    .message-icon-picker-header{border-bottom-color:#333;}
    .message-icon-picker-close{color:#AAA;}
    .message-icon-picker-close:hover{background:transparent;color:#FFF;}
    .message-icon-asset-card{background:#252525;border-color:#3A3A3A;box-shadow:none;}
    .message-icon-asset-card:hover{background:#252525;border-color:#4A4A4A;box-shadow:none;}
    .message-icon-asset-card.selected{border-color:var(--ops-accent);box-shadow:0 0 0 2px rgba(200,101,76,0.22);}
    .message-icon-asset-preview{background:#2A2A2A;color:#BBB;}
    .message-icon-asset-meta{color:#AAA;}
    .message-icon-asset-status{color:var(--ops-accent);}
    .message-icon-asset-card.unsupported .message-icon-asset-status{color:#EF9A9A;}
    .message-icon-asset-card.unsupported:hover{background:#252525;border-color:#3A3A3A;box-shadow:none;}
    .message-icon-picker-empty{background:#202020;border-color:#333;color:#BBB;}
}
"""


MESSAGE_FORM_SCRIPT = r"""
const colorPicker = document.getElementById('colorPicker');
const colorHex = document.getElementById('colorHex');
if (colorPicker?.type === 'color' && colorHex) {
    colorPicker.addEventListener('input', function() {
        colorHex.value = this.value.substring(1).toUpperCase();
    });
    colorHex.addEventListener('input', function() {
        let val = this.value.replace(/[^A-Fa-f0-9]/g, '');
        this.value = val.toUpperCase();
        if (val.length === 6) colorPicker.value = '#' + val;
    });
}
for (const picker of document.querySelectorAll('[data-message-color]')) {
    const hex = picker.querySelector('input[type="text"]');
    const swatch = picker.querySelector('button');
    const popover = picker.querySelector('[popover]');
    const channels = Array.from(picker.querySelectorAll('input[type="range"]'));
    const publicMode = picker.closest('.public-color-group');
    const custom = publicMode?.querySelector('#publicColorCustom');

    function updateSwatch() {
        const color = /^[A-F0-9]{6}$/i.test(hex.value) ? hex.value : '000000';
        swatch.style.backgroundColor = '#' + color;
        channels.forEach((channel, index) => {
            channel.value = parseInt(color.slice(index * 2, index * 2 + 2), 16);
        });
    }

    function syncPublicColor() {
        if (!custom) return;
        hex.disabled = !custom.checked;
        if (!custom.checked && popover.matches(':popover-open')) popover.hidePopover();
    }

    popover.addEventListener('toggle', event => {
        if (event.newState !== 'open') return;
        const anchor = swatch.getBoundingClientRect();
        const bounds = popover.getBoundingClientRect();
        popover.style.left = Math.max(8, Math.min(anchor.left, innerWidth - bounds.width - 8)) + 'px';
        popover.style.top = (anchor.bottom + bounds.height + 12 <= innerHeight
            ? anchor.bottom + 4
            : Math.max(8, anchor.top - bounds.height - 4)) + 'px';
    });
    hex.addEventListener('keydown', event => {
        if (event.key === 'Enter') event.preventDefault();
    });
    hex.addEventListener('input', () => {
        hex.value = hex.value.replace(/[^A-F0-9]/gi, '').toUpperCase();
        if (hex.value.length === 6 || !hex.value) updateSwatch();
    });
    for (const channel of channels) {
        channel.addEventListener('input', () => {
            hex.value = channels.map(input => Number(input.value).toString(16).padStart(2, '0')).join('').toUpperCase();
            updateSwatch();
        });
    }
    publicMode?.addEventListener('change', syncPublicColor);
    hex.form?.addEventListener('reset', () => requestAnimationFrame(() => {
        updateSwatch();
        syncPublicColor();
    }));
    updateSwatch();
    syncPublicColor();
}
let draggedItem = null;
function selectItem(el) {
    const siblings = el.parentElement.querySelectorAll('.tl-item');
    siblings.forEach(s => s.classList.remove('selected'));
    el.classList.add('selected');
}
function filterAudio() {
    const searchInput = document.getElementById('audioSearch');
    const list = document.getElementById('availableAudioList');
    if (!searchInput || !list) return;
    const search = searchInput.value.toLowerCase();
    const items = list.querySelectorAll('.tl-item');
    items.forEach(item => {
        if (item.innerText.toLowerCase().includes(search)) {
            item.style.display = '';
        } else {
            item.style.display = 'none';
            item.classList.remove('selected');
        }
    });
}
function appendHiddenInput(item) {
    if (!item.querySelector('input[type="hidden"]')) {
        const input = document.createElement('input');
        input.type = 'hidden';
        input.name = 'audio_files[]';
        input.value = item.getAttribute('data-value');
        item.appendChild(input);
    }
}
function removeHiddenInput(item) {
    const input = item.querySelector('input[type="hidden"]');
    if (input) input.remove();
}
function moveRight() {
    const selected = document.querySelector('#availableAudioList .tl-item.selected');
    if (selected) {
        selected.classList.remove('selected');
        appendHiddenInput(selected);
        document.getElementById('selectedAudioList').appendChild(selected);
    }
}
function moveLeft() {
    const selected = document.querySelector('#selectedAudioList .tl-item.selected');
    if (selected) {
        selected.classList.remove('selected');
        removeHiddenInput(selected);
        document.getElementById('availableAudioList').appendChild(selected);
        filterAudio();
    }
}
function moveUp() {
    const selected = document.querySelector('#selectedAudioList .tl-item.selected');
    if (selected && selected.previousElementSibling) selected.parentNode.insertBefore(selected, selected.previousElementSibling);
}
function moveDown() {
    const selected = document.querySelector('#selectedAudioList .tl-item.selected');
    if (selected && selected.nextElementSibling) selected.parentNode.insertBefore(selected.nextElementSibling, selected);
}
function messageExpirationSpecificCheckboxes() {
    return Array.from(document.querySelectorAll('.message-expiration-specific'));
}
function buildMessageExpirationValue() {
    const immediate = document.getElementById('messageExpirationImmediate');
    const manual = document.getElementById('messageExpirationManual');
    const afterEnabled = document.getElementById('messageExpirationAfterEnabled');
    const afterMinutes = document.getElementById('messageExpirationAfterMinutes');
    const whenMessage = document.getElementById('messageExpirationWhenMessage');
    const anyMessage = document.getElementById('messageExpirationAnyMessage');
    const specificIds = messageExpirationSpecificCheckboxes().filter(cb => cb.checked).map(cb => cb.value);
    if (!immediate) return '';
    if (immediate.checked) return '0m';
    const onUp = document.getElementById('messageExpirationOnUp');
    const tokens = [];
    if (onUp && onUp.checked) tokens.push('onup');
    if (manual && manual.checked) tokens.push('manual');
    if (afterEnabled && afterEnabled.checked) {
        const minutes = Number(afterMinutes ? afterMinutes.value : '');
        if (Number.isFinite(minutes) && minutes >= 1) tokens.push(String(Math.floor(minutes)) + 'm');
    }
    if (whenMessage && whenMessage.checked) {
        if (anyMessage && anyMessage.checked) tokens.push('msg=*');
        else if (specificIds.length) tokens.push('msg=' + specificIds.join('.'));
    }
    return tokens.length ? tokens.join('|') : 'manual';
}
function syncMessageExpiration() {
    const hidden = document.getElementById('expires');
    const immediate = document.getElementById('messageExpirationImmediate');
    const manual = document.getElementById('messageExpirationManual');
    const afterEnabled = document.getElementById('messageExpirationAfterEnabled');
    const afterMinutes = document.getElementById('messageExpirationAfterMinutes');
    const whenMessage = document.getElementById('messageExpirationWhenMessage');
    const anyMessage = document.getElementById('messageExpirationAnyMessage');
    const panel = document.getElementById('messageExpirationMessagesPanel');
    const onUp = document.getElementById('messageExpirationOnUp');
    const specifics = messageExpirationSpecificCheckboxes();
    if (!hidden || !immediate) return true;
    if (immediate.checked) {
        if (manual) manual.checked = false;
        if (afterEnabled) afterEnabled.checked = false;
        if (whenMessage) whenMessage.checked = false;
        if (anyMessage) anyMessage.checked = false;
        if (onUp) onUp.checked = false;
        specifics.forEach(cb => { cb.checked = false; });
    } else if (manual && afterEnabled && whenMessage && !manual.checked && !afterEnabled.checked && !whenMessage.checked && !(onUp && onUp.checked)) {
        manual.checked = true;
    }
    if (onUp) onUp.disabled = immediate.checked;
    if (manual) manual.disabled = immediate.checked;
    if (afterEnabled) afterEnabled.disabled = immediate.checked;
    if (whenMessage) whenMessage.disabled = immediate.checked;
    if (afterMinutes) {
        if (afterEnabled && afterEnabled.checked) {
            const minutes = Number(afterMinutes.value);
            if (!Number.isFinite(minutes) || minutes < 1) afterMinutes.value = '1';
        }
        afterMinutes.disabled = immediate.checked || !afterEnabled || !afterEnabled.checked;
    }
    if (anyMessage) anyMessage.disabled = immediate.checked || !whenMessage || !whenMessage.checked;
    specifics.forEach(cb => {
        const locked = !!(immediate.checked || !whenMessage || !whenMessage.checked || (anyMessage && anyMessage.checked));
        cb.disabled = locked;
        const label = cb.closest('.md-checkbox-container');
        if (label) label.classList.toggle('message-expiration-any-locked', !!(anyMessage && anyMessage.checked && whenMessage && whenMessage.checked && !immediate.checked));
    });
    if (panel) panel.classList.toggle('message-expiration-panel-disabled', !!(immediate.checked || !whenMessage || !whenMessage.checked));
    hidden.value = buildMessageExpirationValue();
    return true;
}
function toggleMessageExpirationWhenMessage() {
    const whenMessage = document.getElementById('messageExpirationWhenMessage');
    const anyMessage = document.getElementById('messageExpirationAnyMessage');
    if (whenMessage && whenMessage.checked && anyMessage) {
        const specifics = messageExpirationSpecificCheckboxes();
        if (!anyMessage.checked && specifics.every(cb => !cb.checked)) anyMessage.checked = true;
    }
    return syncMessageExpiration();
}
function messageExpirationSelectSpecific(input) {
    const anyMessage = document.getElementById('messageExpirationAnyMessage');
    if (anyMessage && anyMessage.checked) anyMessage.checked = false;
    if (input) input.disabled = false;
    return syncMessageExpiration();
}
function validateMessageExpiration() {
    const hidden = document.getElementById('expires');
    const immediate = document.getElementById('messageExpirationImmediate');
    const afterEnabled = document.getElementById('messageExpirationAfterEnabled');
    const afterMinutes = document.getElementById('messageExpirationAfterMinutes');
    const whenMessage = document.getElementById('messageExpirationWhenMessage');
    const anyMessage = document.getElementById('messageExpirationAnyMessage');
    if (!hidden || !immediate || immediate.checked) return true;
    if (afterEnabled && afterEnabled.checked) {
        const minutes = Number(afterMinutes ? afterMinutes.value : '');
        if (!Number.isFinite(minutes) || minutes < 1) {
            alert('After minutes must be 1 or greater.');
            if (afterMinutes) afterMinutes.focus();
            return false;
        }
    }
    if (whenMessage && whenMessage.checked && !(anyMessage && anyMessage.checked) && messageExpirationSpecificCheckboxes().every(cb => !cb.checked)) {
        alert('Select Any message or at least one message.');
        return false;
    }
    return true;
}
function dragStart(e) {
    draggedItem = e.target;
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', draggedItem.getAttribute('data-value'));
    setTimeout(() => draggedItem.classList.add('dragging'), 0);
}
document.addEventListener('dragend', function(e) {
    if (e.target.classList && e.target.classList.contains('tl-item')) {
        e.target.classList.remove('dragging');
        draggedItem = null;
    }
});
function allowDrop(e) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
}
function dropToAvailable(e) {
    e.preventDefault();
    if (draggedItem && draggedItem.parentElement.id === 'selectedAudioList') {
        removeHiddenInput(draggedItem);
        draggedItem.classList.remove('selected');
        document.getElementById('availableAudioList').appendChild(draggedItem);
        filterAudio();
    }
}
function dropToSelected(e) {
    e.preventDefault();
    if (!draggedItem) return;
    if (draggedItem.parentElement.id === 'availableAudioList') {
        appendHiddenInput(draggedItem);
        draggedItem.classList.remove('selected');
    }
    const list = document.getElementById('selectedAudioList');
    const afterElement = getDragAfterElement(list, e.clientY);
    if (afterElement == null) list.appendChild(draggedItem);
    else list.insertBefore(draggedItem, afterElement);
}
function getDragAfterElement(container, y) {
    const draggableElements = [...container.querySelectorAll('.tl-item:not(.dragging)')];
    return draggableElements.reduce((closest, child) => {
        const box = child.getBoundingClientRect();
        const offset = y - box.top - box.height / 2;
        if (offset < 0 && offset > closest.offset) return { offset: offset, element: child };
        return closest;
    }, { offset: Number.NEGATIVE_INFINITY }).element;
}
let draggedAudioBlock = null;
let activeAudioTtsItem = null;
function escapeHtml(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}
function audioTtsVoiceData() {
    const element = document.getElementById('audioTtsVoiceMap');
    if (!element) return {};
    try {
        return JSON.parse(element.textContent || '{}');
    } catch (_error) {
        return {};
    }
}
function summarizeAudioBlockText(value, limit) {
    const maxLength = Number(limit || 120);
    const text = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    if (text.length <= maxLength) return text;
    return text.slice(0, Math.max(0, maxLength - 3)).trimEnd() + '...';
}
function audioTtsVoiceName(voice, fallbackLabel) {
    const engine = String((voice && voice.engine) || '').trim().toLowerCase();
    const rawLabel = String((voice && (voice.display_name || voice.voice_label || voice.voice)) || fallbackLabel || 'Voice').trim();
    if (engine === 'google' && rawLabel && !/^google\b/i.test(rawLabel)) return 'Google ' + rawLabel;
    return rawLabel || 'Voice';
}
function audioTtsSelectLabel(voice, key) {
    const engine = String((voice && voice.engine) || '').trim().toLowerCase();
    const prefix = engine === 'google' ? 'Cloud: ' : 'Local: ';
    return prefix + audioTtsVoiceName(voice, key);
}
let activeAudioList = null;
function audioBlockList() {
    return activeAudioList || document.getElementById('audioBlockList');
}
function selectAudioBlockList(button) {
    activeAudioList = button?.closest('.tl-panel')?.querySelector('.audio-block-list') || null;
}
function updateAudioBlockEmptyState(list) {
    const empty = list?.querySelector('.audio-block-empty');
    if (empty) empty.hidden = !empty.textContent.trim() || !!list.querySelector('.audio-block-item');
}
function openAudioFilePicker(button) {
    selectAudioBlockList(button);
    const modal = document.getElementById('audioFilePickerModal');
    const backdrop = document.getElementById('audioFilePickerBackdrop');
    if (modal) modal.classList.add('open');
    if (backdrop) backdrop.classList.add('open');
}
function closeAudioFilePicker() {
    const modal = document.getElementById('audioFilePickerModal');
    const backdrop = document.getElementById('audioFilePickerBackdrop');
    if (modal) modal.classList.remove('open');
    if (backdrop) backdrop.classList.remove('open');
}
function audioBlockItemTemplate(data) {
    const kind = data.kind;
    const voiceLabel = kind === 'tts'
        ? audioTtsVoiceName({ engine: data.engine, display_name: data.voiceLabel, voice: data.voice }, data.voice || 'Voice')
        : '';
    const label = kind === 'tts'
        ? ('TTS - ' + voiceLabel + ': ' + summarizeAudioBlockText(data.text || '', 72))
        : (kind === 'plugin' ? data.title : ('Asset - ' + (data.title || data.value || '')));
    const editButton = kind === 'tts'
        ? `<button type="button" class="audio-block-row-button" onclick="editAudioTtsBlock(this)" title="Edit TTS"${data.voiceId ? '' : ' disabled'}><i class="fa-solid fa-pen"></i></button>`
        : '';
    return `
        <div class="audio-block-grip"><i class="fa-solid fa-grip-lines"></i></div>
        <div class="audio-block-content">
            <span class="audio-block-label" title="${escapeHtml(label)}">${escapeHtml(label)}</span>
        </div>
        <div class="audio-block-actions">
            ${editButton}
            <button type="button" class="audio-block-row-button audio-block-delete" onclick="removeAudioBlock(this)" title="Delete"><i class="fa-solid fa-trash"></i></button>
        </div>
        <input type="hidden" name="audio_files[]" value="${escapeHtml(data.value || '')}">
    `;
}
function createAudioBlockElement(data) {
    const item = document.createElement('div');
    item.className = 'audio-block-item';
    item.draggable = true;
    item.setAttribute('data-kind', data.kind === 'tts' || data.kind === 'plugin' ? data.kind : 'file');
    item.setAttribute('data-value', data.value || '');
    item.setAttribute('ondragstart', 'audioBlockDragStart(event)');
    if (data.kind === 'tts') {
        item.setAttribute('data-text', data.text || '');
        item.setAttribute('data-engine', data.engine || '');
        item.setAttribute('data-voice', data.voice || '');
        item.setAttribute('data-voice-label', data.voiceLabel || data.voice || '');
        item.setAttribute('data-voice-id', data.voiceId || '');
    }
    item.innerHTML = audioBlockItemTemplate(data);
    if (data.kind === 'plugin') addPluginAudioLanguagePicker(item);
    return item;
}
function appendAudioBlockItem(item) {
    const list = audioBlockList();
    if (!list || !item) return;
    const empty = list.querySelector('.audio-block-empty');
    item.querySelector('input[type="hidden"]').name = list.dataset.field || 'audio_files[]';
    if (empty) list.insertBefore(item, empty);
    else list.appendChild(item);
    updateAudioBlockEmptyState(list);
}
function addAudioFileBlockFromPicker(button) {
    const name = String(button && button.getAttribute('data-name') || '').trim();
    const supported = String(button && button.getAttribute('data-supported') || '') === '1';
    if (!name || !supported) return;
    appendAudioBlockItem(createAudioBlockElement({ kind: 'file', title: name, value: name }));
    closeAudioFilePicker();
}
function addPluginAudioLanguagePicker(item) {
    const template = document.getElementById('pluginAudioLanguageTemplate');
    if (!template) return;
    const picker = template.content.firstElementChild.cloneNode(true);
    picker.value = item.dataset.value;
    if (picker.selectedIndex === -1) {
        picker.add(new Option('Other clip', item.dataset.value, true, true));
    }
    picker.addEventListener('change', () => {
        item.dataset.value = picker.value;
        item.querySelector('input[name="audio_files[]"]').value = picker.value;
    });
    item.querySelector('.audio-block-content').appendChild(picker);
}
function addPluginAudioBlock(button) {
    selectAudioBlockList(button);
    appendAudioBlockItem(createAudioBlockElement({kind: 'plugin', title: button.dataset.label, value: button.dataset.clip}));
}
function addAudioSilenceBlock(button) {
    selectAudioBlockList(button);
    const template = document.getElementById('audioSilenceTemplate');
    const item = template.content.firstElementChild.cloneNode(true);
    appendAudioBlockItem(item);
    item.querySelector('input[type="number"]').focus();
}
function updateAudioSilenceBlock(control) {
    const item = control.closest('.audio-block-item');
    const amount = item.querySelector('input[type="number"]');
    const unit = item.querySelector('select');
    const milliseconds = Math.round(amount.valueAsNumber * Number(unit.selectedOptions[0].dataset.milliseconds));
    const valid = Number.isSafeInteger(milliseconds) && milliseconds > 0;
    amount.setCustomValidity(valid ? '' : 'Enter a duration of at least one millisecond within the supported range.');
    const value = valid ? 'silence/' + milliseconds + '/' + unit.value : '';
    item.dataset.value = value;
    item.querySelector('input[type="hidden"]').value = value;
}
function removeAudioBlock(button) {
    const item = button && button.closest('.audio-block-item');
    if (!item) return;
    const list = item.parentElement;
    item.remove();
    updateAudioBlockEmptyState(list);
}
function audioBlockDragStart(event) {
    const item = event.target && event.target.closest('.audio-block-item');
    if (!item) return;
    draggedAudioBlock = item;
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', item.getAttribute('data-value') || '');
    setTimeout(function() { item.classList.add('dragging'); }, 0);
}
document.addEventListener('dragend', function(event) {
    if (event.target.classList && event.target.classList.contains('audio-block-item')) {
        event.target.classList.remove('dragging');
        draggedAudioBlock = null;
    }
});
function allowAudioBlockDrop(event) {
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
}
function getAudioBlockAfterElement(container, y) {
    const draggableElements = [...container.querySelectorAll('.audio-block-item:not(.dragging)')];
    return draggableElements.reduce((closest, child) => {
        const box = child.getBoundingClientRect();
        const offset = y - box.top - (box.height / 2);
        if (offset < 0 && offset > closest.offset) return { offset: offset, element: child };
        return closest;
    }, { offset: Number.NEGATIVE_INFINITY }).element;
}
function dropAudioBlock(event) {
    event.preventDefault();
    if (!draggedAudioBlock) return;
    const list = event.currentTarget;
    if (draggedAudioBlock.parentElement !== list) return;
    const afterElement = getAudioBlockAfterElement(list, event.clientY);
    if (!afterElement) list.insertBefore(draggedAudioBlock, list.querySelector(".audio-block-empty"));
    else list.insertBefore(draggedAudioBlock, afterElement);
}
function audioTtsModalElements() {
    return {
        modal: document.getElementById('audioTtsModal'),
        backdrop: document.getElementById('audioTtsBackdrop'),
        title: document.getElementById('audioTtsModalTitle'),
        text: document.getElementById('audioTtsText'),
        voice: document.getElementById('audioTtsVoice'),
        testButton: document.getElementById('audioTtsTestButton'),
        saveButton: document.getElementById('audioTtsSaveButton'),
        status: document.getElementById('audioTtsStatus'),
        preview: document.getElementById('audioTtsPreviewPlayer')
    };
}
function setAudioTtsStatus(message, kind) {
    const elements = audioTtsModalElements();
    if (!elements.status) return;
    const text = String(message || '').trim();
    elements.status.textContent = text;
    elements.status.className = 'audio-block-status';
    if (!text) return;
    elements.status.classList.add('open');
    if (kind === 'error') elements.status.classList.add('error');
    if (kind === 'success') elements.status.classList.add('success');
}
function stopAudioTtsPreview() {
    const preview = audioTtsModalElements().preview;
    if (!preview) return;
    try {
        preview.pause();
    } catch (_error) {
        return;
    }
}
function populateAudioTtsVoiceSelect(selectedId, fallbackLabel) {
    const elements = audioTtsModalElements();
    if (!elements.voice) return;
    const data = audioTtsVoiceData();
    const options = [];
    let foundSelected = false;
    Object.keys(data).forEach(function(key) {
        const voice = data[key] || {};
        const selected = String(selectedId || '') === key;
        if (selected) foundSelected = true;
        options.push(
            '<option value="' + escapeHtml(key) + '"' + (selected ? ' selected' : '') + '>' +
            escapeHtml(audioTtsSelectLabel(voice, key)) +
            '</option>'
        );
    });
    if (selectedId && !foundSelected && fallbackLabel) {
        options.unshift('<option value="" selected>' + escapeHtml('Unavailable - ' + fallbackLabel) + '</option>');
    }
    if (!options.length) {
        options.push('<option value="">No TTS voices available</option>');
    }
    elements.voice.innerHTML = options.join('');
    if (!selectedId && elements.voice.options.length > 0) elements.voice.selectedIndex = 0;
}
function updateAudioTtsActionState() {
    const elements = audioTtsModalElements();
    const hasText = !!String(elements.text ? elements.text.value : '').trim();
    const hasVoice = !!String(elements.voice ? elements.voice.value : '').trim();
    const disabled = !(hasText && hasVoice);
    if (elements.testButton) elements.testButton.disabled = disabled;
    if (elements.saveButton) elements.saveButton.disabled = disabled;
}
function openAudioTtsModal(button) {
    selectAudioBlockList(button);
    activeAudioTtsItem = null;
    const elements = audioTtsModalElements();
    if (elements.title) elements.title.textContent = 'Add TTS';
    if (elements.saveButton) elements.saveButton.textContent = 'Add TTS';
    if (elements.text) elements.text.value = '';
    populateAudioTtsVoiceSelect('', '');
    setAudioTtsStatus('');
    if (elements.preview) {
        elements.preview.style.display = 'none';
        elements.preview.removeAttribute('src');
        elements.preview.load();
    }
    if (elements.modal) elements.modal.classList.add('open');
    if (elements.backdrop) elements.backdrop.classList.add('open');
    updateAudioTtsActionState();
    if (elements.text) elements.text.focus();
}
function closeAudioTtsModal() {
    activeAudioTtsItem = null;
    stopAudioTtsPreview();
    const elements = audioTtsModalElements();
    if (elements.modal) elements.modal.classList.remove('open');
    if (elements.backdrop) elements.backdrop.classList.remove('open');
}
function editAudioTtsBlock(button) {
    selectAudioBlockList(button);
    const item = button && button.closest('.audio-block-item');
    if (!item) return;
    activeAudioTtsItem = item;
    const elements = audioTtsModalElements();
    if (elements.title) elements.title.textContent = 'Edit TTS';
    if (elements.saveButton) elements.saveButton.textContent = 'Save TTS';
    if (elements.text) elements.text.value = item.getAttribute('data-text') || '';
    populateAudioTtsVoiceSelect(item.getAttribute('data-voice-id') || '', item.getAttribute('data-voice-label') || item.getAttribute('data-voice') || '');
    setAudioTtsStatus('');
    if (elements.preview) {
        elements.preview.style.display = 'none';
        elements.preview.removeAttribute('src');
        elements.preview.load();
    }
    if (elements.modal) elements.modal.classList.add('open');
    if (elements.backdrop) elements.backdrop.classList.add('open');
    updateAudioTtsActionState();
    if (elements.text) elements.text.focus();
}
function buildAudioTtsPayload() {
    const elements = audioTtsModalElements();
    const voiceId = String(elements.voice ? elements.voice.value : '').trim();
    const text = String(elements.text ? elements.text.value : '');
    if (!voiceId) throw new Error('Select a TTS voice first.');
    if (!text.trim()) throw new Error('Enter TTS text first.');
    const voice = audioTtsVoiceData()[voiceId];
    if (!voice) throw new Error('Selected TTS voice is not available.');
    const payload = {
        engine: voice.engine,
        voice: voice.voice,
        voice_label: voice.voice_label || voice.display_name || voice.voice,
        text: text
    };
    if (voice.engine === 'piper') {
        payload.model_path = voice.model_path || '';
        payload.config_path = voice.config_path || '';
        if (voice.sample_rate) payload.sample_rate = Number(voice.sample_rate);
    }
    return { payload: payload, voiceId: voiceId, text: text };
}
function encodeAudioTtsToken(payload) {
    const jsonText = JSON.stringify(payload);
    const bytes = new TextEncoder().encode(jsonText);
    let binary = '';
    bytes.forEach(function(byte) { binary += String.fromCharCode(byte); });
    return '%tts(' + btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '') + ')';
}
function saveAudioTtsBlock() {
    let built;
    try {
        built = buildAudioTtsPayload();
    } catch (error) {
        setAudioTtsStatus(error && error.message ? error.message : 'Unable to save TTS block.', 'error');
        return;
    }
    const item = createAudioBlockElement({
        kind: 'tts',
        value: encodeAudioTtsToken(built.payload),
        text: built.text,
        engine: built.payload.engine,
        voice: built.payload.voice,
        voiceLabel: built.payload.voice_label,
        voiceId: built.voiceId
    });
    if (activeAudioTtsItem?.parentNode) {
        item.querySelector('input[type="hidden"]').name = activeAudioTtsItem.querySelector('input[type="hidden"]').name;
        activeAudioTtsItem.replaceWith(item);
    } else {
        appendAudioBlockItem(item);
    }
    closeAudioTtsModal();
}
async function testAudioTts() {
    let built;
    try {
        built = buildAudioTtsPayload();
    } catch (error) {
        setAudioTtsStatus(error && error.message ? error.message : 'Unable to test TTS block.', 'error');
        return;
    }
    const elements = audioTtsModalElements();
    setAudioTtsStatus('Generating');
    try {
        const response = await fetch('/messages/tts-preview', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify({ voice_id: built.voiceId, text: built.text })
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok || !payload.preview_url) {
            throw new Error((payload && payload.error) ? payload.error : 'Preview failed.');
        }
        if (elements.preview) {
            stopAudioTtsPreview();
            elements.preview.src = payload.preview_url + '&_=' + encodeURIComponent(String(Date.now()));
            elements.preview.style.display = 'block';
            elements.preview.load();
            await elements.preview.play();
        }
        setAudioTtsStatus('');
    } catch (error) {
        setAudioTtsStatus(error && error.message ? error.message : 'Preview failed.', 'error');
    }
}
let activeVariableFieldId = '';
let activeVariableWizardKey = '';
const variableWizardTitles = {
    'date': 'Date',
    'date+time': 'Date + Time',
    'time': 'Time',
    'sender': 'Sender',
    'api': 'API',
    'recipients': 'Recipients'
};
const publicMessageToggle = document.getElementById('usePublicMessage');
publicMessageToggle?.addEventListener('change', () => {
    const fields = document.getElementById('publicMessageFields');
    fields.hidden = !publicMessageToggle.checked;
    fields.disabled = !publicMessageToggle.checked;
});
function openVariableGuide(fieldId) {
    activeVariableFieldId = fieldId || '';
    const statusChoice = document.getElementById('messageVariableStatusChoice');
    if (statusChoice) statusChoice.style.display = (['shortmessage', 'public_shortmessage'].includes(activeVariableFieldId)) ? 'none' : '';
    const modal = document.getElementById('messageVariableModal');
    const backdrop = document.getElementById('messageVariableBackdrop');
    if (modal) modal.classList.add('open');
    if (backdrop) backdrop.classList.add('open');
    showVariableList();
}
function closeVariableGuide() {
    const modal = document.getElementById('messageVariableModal');
    const backdrop = document.getElementById('messageVariableBackdrop');
    if (modal) modal.classList.remove('open');
    if (backdrop) backdrop.classList.remove('open');
    activeVariableWizardKey = '';
}
function insertVariableSnippet(snippet) {
    const field = document.getElementById(activeVariableFieldId);
    if (!field) {
        closeVariableGuide();
        return;
    }
    if (field.insertMarkdownVariable?.(snippet)) {
        closeVariableGuide();
        return;
    }
    const currentValue = field.value || '';
    const start = typeof field.selectionStart === 'number' ? field.selectionStart : currentValue.length;
    const end = typeof field.selectionEnd === 'number' ? field.selectionEnd : currentValue.length;
    field.value = currentValue.slice(0, start) + snippet + currentValue.slice(end);
    const caret = start + snippet.length;
    if (typeof field.setSelectionRange === 'function') field.setSelectionRange(caret, caret);
    try {
        field.dispatchEvent(new Event('input', { bubbles: true }));
        field.dispatchEvent(new Event('change', { bubbles: true }));
    } catch (_error) {
        if (activeVariableFieldId === 'audioTtsText') updateAudioTtsActionState();
    }
    field.focus();
    closeVariableGuide();
}
function setVariableWizardTitle(text) {
    const title = document.getElementById('messageVariableTitle');
    if (title) title.textContent = text || 'Insert Variable';
}
function showVariableList() {
    activeVariableWizardKey = '';
    const listView = document.getElementById('messageVariableListView');
    if (listView) listView.style.display = 'grid';
    document.querySelectorAll('.message-variable-wizard').forEach(el => el.classList.remove('open'));
    const back = document.getElementById('messageVariableBack');
    if (back) back.classList.remove('visible');
    setVariableWizardTitle('Insert Variable');
}
function openVariableWizard(key) {
    if (key === 'productname') {
        insertVariableSnippet('${productname}');
        return;
    }
    if (key === 'monitorname') {
        insertVariableSnippet('${monitorname}');
        return;
    }
    if (key === 'status') {
        insertVariableSnippet('${status}');
        return;
    }
    activeVariableWizardKey = key || '';
    const listView = document.getElementById('messageVariableListView');
    if (listView) listView.style.display = 'none';
    document.querySelectorAll('.message-variable-wizard').forEach(el => {
        el.classList.toggle('open', el.getAttribute('data-variable-key') === key);
    });
    const back = document.getElementById('messageVariableBack');
    if (back) back.classList.add('visible');
    setVariableWizardTitle(variableWizardTitles[key] || 'Insert Variable');
}
function variableFieldValue(id) {
    const field = document.getElementById(id);
    return field ? String(field.value || '').trim() : '';
}
function setVariableFieldValue(id, value) {
    const field = document.getElementById(id);
    if (!field) return;
    field.value = value;
    field.focus();
}
function insertVariableWithOption(baseKey, optionValue) {
    const key = String(baseKey || '').trim();
    const option = String(optionValue || '').trim();
    if (!key) return;
    if (!option) {
        insertVariableSnippet('${' + key + '}');
        return;
    }
    insertVariableSnippet('${' + key + ':' + option + '}');
}
function insertRecipientsVariable() {
    const options = new URLSearchParams();
    if (document.getElementById('messageRecipientsAnd').checked) options.set('and', '1');
    if (document.getElementById('messageRecipientsExcludeWidgets').checked) options.set('exclude_web_widgets', '1');
    document.querySelectorAll('#messageRecipientNames [data-recipient-group]').forEach((input) => {
        const label = input.value.trim();
        if (label) options.set('group.' + input.dataset.recipientGroup, label);
    });
    insertVariableWithOption('recipients', options.toString());
}
function insertApiVariable() {
    const url = variableFieldValue('messageVariableApiUrl');
    if (!url) {
        alert('Enter an API URL first.');
        return;
    }
    insertVariableSnippet('${api:' + url + '}');
}
async function testVariableApi() {
    const url = variableFieldValue('messageVariableApiUrl');
    const progress = document.getElementById('messageVariableApiProgress');
    const statusLine = document.getElementById('messageVariableApiStatus');
    const resultBox = document.getElementById('messageVariableApiResult');
    if (!resultBox || !progress || !statusLine) return;
    progress.textContent = '';
    progress.classList.remove('open');
    statusLine.textContent = '';
    statusLine.classList.remove('open');
    resultBox.textContent = '';
    resultBox.classList.remove('open');
    if (!url) {
        statusLine.textContent = 'Enter an API URL first.';
        statusLine.classList.add('open');
        return;
    }
    progress.textContent = 'Testing...';
    progress.classList.add('open');
    try {
        const response = await fetch('/messages/variable-api-test', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify({ url: url })
        });
        const payload = await response.json();
        progress.textContent = '';
        progress.classList.remove('open');
        const statusCode = Number(payload.status_code || 0);
        statusLine.textContent = statusCode > 0 ? 'HTTP ' + statusCode : (payload.error || 'API test failed.');
        statusLine.classList.add('open');
        if (!response.ok || !payload.ok) {
            return;
        }
        if (payload.result) {
            resultBox.textContent = payload.result;
            resultBox.classList.add('open');
        }
    } catch (_error) {
        progress.textContent = '';
        progress.classList.remove('open');
        statusLine.textContent = 'API test failed.';
        statusLine.classList.add('open');
    }
}
let publicIconPicker = false;
function messageIconElements(isPublic = publicIconPicker) {
    const prefix = isPublic ? "public_" : "";
    return {
        input: document.getElementById(prefix + 'messageIconValue'),
        preview: document.getElementById(prefix + 'messageIconPreview'),
        name: document.getElementById(prefix + 'messageIconName'),
        meta: document.getElementById(prefix + 'messageIconMeta'),
        note: document.getElementById(prefix + 'messageIconTransparencyNote'),
        clear: document.getElementById(prefix + 'messageIconClear'),
        modal: document.getElementById('messageIconPickerModal'),
        backdrop: document.getElementById('messageIconPickerBackdrop')
    };
}
function messageIconPreviewHtml(kind, url, name) {
    if (kind === 'image' && url) {
        return '<img src="' + url + '" alt="' + (name || 'Selected icon') + '">';
    }
    if (kind === 'audio') return '<i class="fa-solid fa-music"></i>';
    if (kind === 'text') return '<i class="fa-solid fa-file-lines"></i>';
    if (kind === 'missing') return '<i class="fa-solid fa-triangle-exclamation"></i>';
    return '<i class="fa-solid fa-image"></i>';
}
function setMessageIconSelectedCard(name) {
    document.querySelectorAll('.message-icon-asset-card.selected').forEach(function(card) {
        card.classList.remove('selected');
    });
    if (!name) return;
    document.querySelectorAll('.message-icon-asset-card').forEach(function(card) {
        if (card.getAttribute('data-name') === name) {
            card.classList.add('selected');
        }
    });
}
function updateMessageIconWarning(name, transparent, previewKind, isPublic) {
    const note = messageIconElements(isPublic).note;
    if (!note) return;
    const show = !!name && previewKind === 'image' && !transparent;
    note.classList.toggle('open', show);
}
function clearMessageIconPickerMessage() {
    return;
}
function setMessageIconSelection(name, url, transparent, previewKind, metaText, isPublic = publicIconPicker) {
    const elements = messageIconElements(isPublic);
    if (!elements.input || !elements.preview || !elements.name || !elements.meta) return;
    const hasValue = !!name;
    elements.input.value = hasValue ? name : '';
    elements.input.dataset.url = hasValue ? (url || '') : '';
    elements.input.dataset.transparent = transparent ? '1' : '0';
    elements.input.dataset.previewKind = hasValue ? (previewKind || 'image') : 'empty';
    elements.input.dataset.meta = hasValue ? (metaText || '') : '';
    elements.preview.innerHTML = hasValue ? messageIconPreviewHtml(previewKind || 'image', escapeHtml(url || ''), escapeHtml(name)) : '<i class="fa-solid fa-image"></i>';
    elements.name.textContent = hasValue ? name : (isPublic ? 'Inherit from main' : 'No icon selected');
    elements.meta.textContent = hasValue ? (metaText || '') : '';
    if (elements.clear) elements.clear.disabled = !hasValue;
    setMessageIconSelectedCard(hasValue ? name : '');
    updateMessageIconWarning(hasValue ? name : '', !!transparent, hasValue ? (previewKind || 'image') : 'empty', isPublic);
}
function openMessageIconPicker(isPublic = false) {
    publicIconPicker = isPublic;
    const elements = messageIconElements();
    setMessageIconSelectedCard(elements.input?.value);
    if (!elements.modal || !elements.backdrop) return;
    clearMessageIconPickerMessage();
    elements.modal.classList.add('open');
    elements.backdrop.classList.add('open');
}
function closeMessageIconPicker() {
    const elements = messageIconElements();
    if (!elements.modal || !elements.backdrop) return;
    elements.modal.classList.remove('open');
    elements.backdrop.classList.remove('open');
}
function clearMessageIconSelection(isPublic = false) {
    setMessageIconSelection('', '', false, 'empty', '', isPublic);
}
function chooseMessageIconAsset(button) {
    if (!button) return;
    const supported = button.getAttribute('data-supported') === '1';
    if (!supported) return;
    setMessageIconSelection(
        button.getAttribute('data-name') || '',
        button.getAttribute('data-url') || '',
        button.getAttribute('data-transparent') === '1',
        button.getAttribute('data-preview-kind') || 'image',
        button.getAttribute('data-meta') || ''
    );
    closeMessageIconPicker();
}
let publicImagePicker = false;
function toggleMessageImagePicker(open, isPublic = false) {
    if (open) publicImagePicker = isPublic;
    for (const id of ['messageImagePickerModal', 'messageImagePickerBackdrop']) {
        document.getElementById(id)?.classList.toggle('open', open);
    }
}
function setMessageImageSelection(name, url, isPublic = publicImagePicker) {
    const prefix = isPublic ? 'public_' : '';
    document.getElementById(prefix + 'messageImageValue').value = name;
    document.getElementById(prefix + 'messageImageName').textContent = name || (isPublic ? 'Inherit from main' : 'No image selected');
    const preview = document.getElementById(prefix + 'messageImagePreview');
    const element = document.createElement(url ? 'img' : 'i');
    if (url) {
        element.src = url;
        element.alt = '';
    } else {
        element.className = 'fa-solid fa-image';
    }
    preview.replaceChildren(element);
}
function chooseMessageImageAsset(button) {
    if (button.dataset.supported !== '1') return;
    setMessageImageSelection(button.dataset.name, button.dataset.url);
    toggleMessageImagePicker(false);
}
document.addEventListener('keydown', function(event) {
    if (event.key === 'Escape') {
        closeVariableGuide();
        closeMessageIconPicker();
        toggleMessageImagePicker(false);
        closeAudioFilePicker();
        closeAudioTtsModal();
    }
});
document.addEventListener('DOMContentLoaded', function() {
    document.querySelectorAll('.audio-block-item[data-kind="plugin"]').forEach(addPluginAudioLanguagePicker);
    syncMessageExpiration();
    for (const fontPicker of document.querySelectorAll('#font, #public_font')) {
        const updateFontPreview = () => {
            const family = fontPicker.selectedOptions[0]?.style.fontFamily || '';
            fontPicker.style.fontFamily = family;
            (fontPicker.id === 'public_font' ? document.getElementById('publicMessageFields') : fontPicker.form)?.style.setProperty('--message-preview-font', family);
        };
        fontPicker.addEventListener('change', updateFontPreview);
        fontPicker.form?.addEventListener('reset', () => requestAnimationFrame(updateFontPreview));
        updateFontPreview();
    }
});
document.addEventListener('submit', function(event) {
    if (!event.target || !event.target.querySelector) return;
    const hasMessageFields = !!(
        event.target.querySelector('input[name="audio_files[]"]') ||
        event.target.querySelector('#shortmessage') ||
        event.target.querySelector('#longmessage')
    );
    const enabled = event.target.querySelector('[data-broadcast-enabled]');
    if (hasMessageFields && (!enabled || enabled.checked)) {
        const shortField = event.target.querySelector('#shortmessage');
        const longField = event.target.querySelector('#longmessage');
        const audioFields = Array.from(event.target.querySelectorAll('input[name="audio_files[]"]'));
        const hasText = !!(
            (shortField && String(shortField.value || '').trim()) ||
            (longField && String(longField.value || '').trim())
        );
        const hasAudio = audioFields.some(function(field) {
            return !!String(field.value || '').trim();
        });
        const hasImage = !!event.target.querySelector('#messageImageValue')?.value;
        if (!hasText && !hasAudio && !hasImage) {
            alert('Enter a message or add audio or an image.');
            event.preventDefault();
            return;
        }
    }
    if (!event.target.querySelector('#expires')) return;
    syncMessageExpiration();
    if (!validateMessageExpiration()) event.preventDefault();
});
"""


def message_multiline_text(value):
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n")


def message_font_field_html(selected="", *, public=False):
    from srv.web.font_support import message_font_picker

    options, faces = message_font_picker(selected)
    field = "public_font" if public else "font"
    label = "Public Font" if public else "Font"
    if public:
        options = options.replace("System default", "Inherit from main", 1)
    return f'''            <div class="form-group">
                <style>
                    {faces}
                    @supports (appearance: base-select) {{
                        #{field}, #{field}::picker(select) {{ appearance: base-select; }}
                        #{field}::picker(select) {{ max-height: min(60vh, 32rem); overflow: auto; font-family: var(--ops-ui-font, system-ui); }}
                    }}
                </style>
                <label class="main-label" for="{field}">{label}</label>
                <select name="{field}" id="{field}" class="form-control">{options}</select>
            </div>
'''


def message_variable_field_html(field_id, label, control_html, help_text="", *, without_divider=False):
    help_html = f'<p class="help-text">{help_text}</p>' if help_text else ""
    wrap_class = "message-variable-wrap"
    if field_id in {"shortmessage", "public_shortmessage"}:
        wrap_class += " message-variable-wrap-short"
    elif field_id in {"longmessage", "public_longmessage"}:
        wrap_class += " message-variable-wrap-long"
    group_class = "form-group message-no-divider" if without_divider else "form-group"
    return f"""            <div class="{group_class}">
                <label class="main-label" for="{h(field_id)}">{h(label)}</label>
                {help_html}
                <div class="{wrap_class}">
                    {control_html}
                    <button type="button" class="message-variable-badge" onclick="openVariableGuide('{h(field_id)}')" title="Insert Variable">&#36;&#123;x&#125;</button>
                </div>
            </div>
"""


def public_message_form_fields(form):
    if "use_public_message" not in form:
        return None
    return {
        "shortmessage": form.get("public_shortmessage", ""),
        "audio": ":".join(value.strip() for value in form.getlist("public_audio_files[]") if value.strip()),
        "icon": form.get("public_icon", ""),
        "image": form.get("public_image", ""),
        "font": normalize_message_font(form.get("public_font", "")),
        "color": form.get("public_color", "") if form.get("public_color_mode") == "custom" else "",
        "longmessage": message_multiline_text(form.get("public_longmessage", "")),
    }


def public_message_from_form(form, saved=None):
    fields = public_message_form_fields(form)
    if fields is None:
        return None
    current = public_message_values(saved) or {}
    entries = split_audio_entries(fields["audio"])
    if entries:
        allowed = {item["name"] for item in _audio_picker_options() if item["supported"]}
        allowed.update(split_audio_entries(current.get("audio")))
        if any(entry not in allowed and not decode_tts_token(entry)
               and silence_duration(entry) is None for entry in entries):
            raise RuntimeError("Select public audio from Assets.")
    fields["audio"] = join_audio_entries(entries)
    fields["icon"] = resolve_message_icon_value(fields["icon"], current.get("icon"))
    fields["image"] = resolve_message_image_value(fields["image"], current.get("image"))
    color = fields["color"].lstrip("#")
    fields["color"] = color.upper() if re.fullmatch(r"[A-Fa-f0-9]{6}", color) else ""
    return json.dumps(fields)


def message_color_picker_html(value="", *, public=False, disabled=False):
    color = str(value or "").strip().lstrip("#").upper()
    color = color if re.fullmatch(r"[A-F0-9]{6}", color) else ""
    swatch = color or "000000"
    field = "public_color" if public else "color"
    field_id = "publicColorHex" if public else "colorHex"
    swatch_id = "publicColor" if public else "colorPicker"
    label = "Public color" if public else "Color"
    hex_input = f"""<input type="text" class="form-control" id="{field_id}" name="{field}" value="{swatch if public else color}"
           aria-label="{label} hex value" placeholder="000000" style="width:150px"
           autocomplete="off" spellcheck="false" maxlength="6"{' pattern="[A-Fa-f0-9]{6}" required' if public else ''}{' disabled' if disabled else ''}>"""
    controls = "".join(
        f'<label>{channel}<input type="range" min="0" max="255" value="{int(swatch[index:index + 2], 16)}"></label>'
        for channel, index in (("Red", 0), ("Green", 2), ("Blue", 4))
    )
    return f"""<div class="color-picker-container" data-message-color>
    <button type="button" id="{swatch_id}" class="color-picker-input" popovertarget="{swatch_id}Popover"
            aria-label="Choose {label.lower()}" style="background-color:#{swatch}"></button>
    {'' if public else hex_input}
    <div class="message-color-popover" id="{swatch_id}Popover" popover>
        {hex_input if public else ''}
        <div class="message-color-channels">{controls}</div>
    </div>
</div>"""


def public_message_fields_html(saved=None, *, form=None, shared_audio=True):
    fields = public_message_values(saved) if form is None else public_message_form_fields(form)
    checked = " checked" if fields is not None else ""
    hidden = "" if fields is not None else " hidden"
    values = fields or {}
    short_field = (
        '<input type="text" id="public_shortmessage" name="public_shortmessage" class="form-control" placeholder="Inherit from main" '
        f'value="{h(values.get("shortmessage", ""))}">'
    )
    short_html = message_variable_field_html("public_shortmessage", "Public Short Message", short_field)
    long_html = message_variable_field_html(
        "public_longmessage", "Public Long Message", long_message_editor_html(values.get("longmessage"), field_id="public_longmessage", placeholder="Inherit from main"),
    )
    entries = split_audio_entries(values.get("audio"))
    audio = audio_transfer_html([], entries, public=True, shared=shared_audio)
    icon = message_icon_field_html(values.get("icon"), public=True)
    image = message_image_field_html(values.get("image"), public=True)
    font = message_font_field_html(values.get("font"), public=True)
    color = str(values.get("color") or "").lstrip("#")
    custom = bool(re.fullmatch(r"[A-Fa-f0-9]{6}", color))
    return f"""<section class="message-public-section">
<label class="md-checkbox-container">
    <input type="checkbox" name="use_public_message" id="usePublicMessage" value="1"
           aria-controls="publicMessageFields" aria-describedby="publicMessageDescription"{checked}>
    <span class="md-checkmark" aria-hidden="true"></span>
    <span>Use a separate message for public endpoints</span>
</label>
<p class="help-text" id="publicMessageDescription">Set overrides for web widgets and outbound calls configured for the public audience.</p>
<fieldset class="public-message-fields" id="publicMessageFields"{hidden}{' disabled' if hidden else ''}>
<div class="form-group"><label class="main-label">Public Audio</label>{audio}</div>
{short_html}{long_html}{icon}{image}{font}
<div class="form-group public-color-group">
    <div class="main-label" id="publicColorLabel">Public Color</div>
    <div class="md-radio-group" role="radiogroup" aria-labelledby="publicColorLabel">
        <label class="md-radio-option">
            <input type="radio" name="public_color_mode" value="inherit"{'' if custom else ' checked'}>
            <span>Inherit from main</span>
        </label>
        <label class="md-radio-option">
            <input type="radio" id="publicColorCustom" name="public_color_mode" value="custom"{' checked' if custom else ''}>
            <span>Custom color</span>
        </label>
    </div>
    {message_color_picker_html(color or "000000", public=True, disabled=not custom)}
</div>
</fieldset>
</section>"""


def material_radio_group_html(name, options, selected="", onchange="", required=False):
    rows = []
    for index, (value, label) in enumerate(options):
        checked = ' checked' if str(selected) == str(value) else ""
        onchange_attr = f' onchange="{h(onchange)}"' if onchange else ""
        required_attr = " required" if required and index == 0 else ""
        rows.append(
            f"""                    <label class="md-radio-option">
                        <input type="radio" name="{h(name)}" value="{h(value)}"{checked}{required_attr}{onchange_attr}>
                        <span class="md-radio-indicator"></span>
                        <span class="md-radio-text">{h(label)}</span>
                    </label>"""
        )
    return '<div class="md-radio-group">\n' + "\n".join(rows) + "\n                </div>"


def message_variable_guide_html(extra_choices_html="", *, recipient_groups=()):
    recipient_names = "".join(
        f'<label class="message-variable-row"><span>{h(group.get("name") or group["id"])}</span>'
        f'<input type="text" class="form-control" data-recipient-group="{h(group["id"])}"></label>'
        for group in recipient_groups
    )
    recipient_name_options = (
        f'<details><summary>Use different names for recipient groups</summary>'
        f'<div class="message-recipient-names" id="messageRecipientNames">{recipient_names}</div></details>'
        if recipient_names else ""
    )
    return f"""
    <div id="messageVariableBackdrop" class="message-variable-modal-backdrop" onclick="closeVariableGuide()"></div>
    <div id="messageVariableModal" class="message-variable-modal" role="dialog" aria-modal="true" aria-labelledby="messageVariableTitle">
        <div class="message-variable-modal-header">
            <h2 id="messageVariableTitle">Insert Variable</h2>
            <div class="message-variable-modal-header-actions">
                <button type="button" id="messageVariableBack" class="message-variable-modal-back" onclick="showVariableList()">Back</button>
                <button type="button" class="message-variable-modal-close" onclick="closeVariableGuide()" aria-label="Close">&times;</button>
            </div>
        </div>
        <div class="message-variable-modal-body">
            <div id="messageVariableListView" class="message-variable-list">
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('date')">Date</button>
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('date+time')">Date + Time</button>
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('time')">Time</button>
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('sender')">Sender</button>
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('recipients')">Recipients</button>
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('api')">API</button>
                <button type="button" class="message-variable-choice" onclick="openVariableWizard('productname')">Product Name</button>
                {extra_choices_html}
            </div>

            <div class="message-variable-wizard" data-variable-key="date">
                <div class="message-variable-row">
                    <label>Choose a date format</label>
                    <div class="message-variable-option-list">
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date', '')">
                            <strong>Default</strong>
                            <span>06/22/2026</span>
                            <span class="message-variable-preview">${{date}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date', 'MM/DD/YYYY')">
                            <strong>US Long</strong>
                            <span>06/22/2026</span>
                            <span class="message-variable-preview">${{date:MM/DD/YYYY}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date', 'MM/DD/YY')">
                            <strong>US Short</strong>
                            <span>06/22/26</span>
                            <span class="message-variable-preview">${{date:MM/DD/YY}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date', 'YYYY-MM-DD')">
                            <strong>ISO</strong>
                            <span>2026-06-22</span>
                            <span class="message-variable-preview">${{date:YYYY-MM-DD}}</span>
                        </button>
                    </div>
                </div>
            </div>

            <div class="message-variable-wizard" data-variable-key="date+time">
                <div class="message-variable-row">
                    <label>Choose a date and time format</label>
                    <div class="message-variable-option-list">
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date+time', '')">
                            <strong>Default</strong>
                            <span>06/22/2026 03:04 PM</span>
                            <span class="message-variable-preview">${{date+time}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date+time', 'MM/DD/YYYY hh:mm A')">
                            <strong>US 12-Hour</strong>
                            <span>06/22/2026 03:04 PM</span>
                            <span class="message-variable-preview">${{date+time:MM/DD/YYYY hh:mm A}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date+time', 'MM/DD/YYYY HH:mm:ss')">
                            <strong>US 24-Hour With Seconds</strong>
                            <span>06/22/2026 15:04:05</span>
                            <span class="message-variable-preview">${{date+time:MM/DD/YYYY HH:mm:ss}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('date+time', 'YYYY-MM-DD HH:mm:ss')">
                            <strong>ISO</strong>
                            <span>2026-06-22 15:04:05</span>
                            <span class="message-variable-preview">${{date+time:YYYY-MM-DD HH:mm:ss}}</span>
                        </button>
                    </div>
                </div>
            </div>

            <div class="message-variable-wizard" data-variable-key="time">
                <div class="message-variable-row">
                    <label>Choose a time format</label>
                    <div class="message-variable-option-list">
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('time', '')">
                            <strong>Default</strong>
                            <span>03:04 PM</span>
                            <span class="message-variable-preview">${{time}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('time', 'hh:mm A')">
                            <strong>12-Hour</strong>
                            <span>03:04 PM</span>
                            <span class="message-variable-preview">${{time:hh:mm A}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('time', 'hh:mm:ss A')">
                            <strong>12-Hour With Seconds</strong>
                            <span>03:04:05 PM</span>
                            <span class="message-variable-preview">${{time:hh:mm:ss A}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('time', 'HH:mm')">
                            <strong>24-Hour</strong>
                            <span>15:04</span>
                            <span class="message-variable-preview">${{time:HH:mm}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('time', 'HH:mm:ss')">
                            <strong>24-Hour With Seconds</strong>
                            <span>15:04:05</span>
                            <span class="message-variable-preview">${{time:HH:mm:ss}}</span>
                        </button>
                    </div>
                </div>
            </div>

            <div class="message-variable-wizard" data-variable-key="sender">
                <div class="message-variable-row">
                    <label>Choose sender information</label>
                    <div class="message-variable-option-list">
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('sender', '')">
                            <strong>Default</strong>
                            <span>Name and number when available</span>
                            <span class="message-variable-preview">${{sender}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('sender', '[CNAM] [CID]')">
                            <strong>Name + Number</strong>
                            <span>Caller name followed by caller ID number</span>
                            <span class="message-variable-preview">${{sender:[CNAM] [CID]}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('sender', '[CNAM]')">
                            <strong>Name Only</strong>
                            <span>Caller or sender name only</span>
                            <span class="message-variable-preview">${{sender:[CNAM]}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('sender', '[CID]')">
                            <strong>Number Only</strong>
                            <span>Caller ID number only</span>
                            <span class="message-variable-preview">${{sender:[CID]}}</span>
                        </button>
                        <button type="button" class="message-variable-option" onclick="insertVariableWithOption('sender', '[USERNAME]')">
                            <strong>Username Only</strong>
                            <span>Web or API username only</span>
                            <span class="message-variable-preview">${{sender:[USERNAME]}}</span>
                        </button>
                    </div>
                </div>
            </div>

            <div class="message-variable-wizard" data-variable-key="recipients">
                {recipient_name_options}
                <label class="md-checkbox-container">
                    <input type="checkbox" id="messageRecipientsExcludeWidgets">
                    <span class="md-checkmark" aria-hidden="true"></span>
                    <span>Exclude groups that only contain Web Widgets</span>
                </label>
                <label class="md-checkbox-container">
                    <input type="checkbox" id="messageRecipientsAnd">
                    <span class="md-checkmark" aria-hidden="true"></span>
                    <span>Add “and” before the last recipient</span>
                </label>
                <div class="message-variable-actions">
                    <button type="button" class="message-variable-primary" onclick="insertRecipientsVariable()">Insert Variable</button>
                </div>
            </div>

            <div class="message-variable-wizard" data-variable-key="api">
                <div class="message-variable-row">
                    <label for="messageVariableApiUrl">API URL</label>
                    <input type="text" id="messageVariableApiUrl" class="form-control" placeholder="https://www.example.com/something">
                    <div class="hint">Enter an HTTP or HTTPS URL to fetch when the message is sent.</div>
                </div>
                <div class="message-variable-actions">
                    <button type="button" class="message-variable-secondary" onclick="testVariableApi()">Test</button>
                    <button type="button" class="message-variable-primary" onclick="insertApiVariable()">Insert Variable</button>
                </div>
                <div id="messageVariableApiProgress" class="message-variable-status"></div>
                <div id="messageVariableApiStatus" class="message-variable-status"></div>
                <div id="messageVariableApiResult" class="message-variable-test-result"></div>
            </div>
        </div>
    </div>"""


def message_expiration_field_html(available_messages, current_value="manual", include_on_up=False):
    state = message_expiration_state(current_value)
    immediate_checked = " checked" if state["immediate"] else ""
    manual_checked = " checked" if state["manual"] else ""
    after_checked = " checked" if state["after_enabled"] else ""
    when_checked = " checked" if state["when_message"] else ""
    any_checked = " checked" if state["any_message"] else ""
    on_up_checked = " checked" if state.get("on_up") else ""
    on_up_disabled = " disabled" if state["immediate"] else ""
    on_up_html = ""
    if include_on_up:
        on_up_html = f"""                    <label class="md-checkbox-container">
                        <input type="checkbox" id="messageExpirationOnUp" name="expiration_on_up" value="1" onchange="syncMessageExpiration()"{on_up_checked}{on_up_disabled}>
                        <span class="md-checkmark"></span>
                        <span class="message-expiration-text">
                            <span class="message-expiration-title">On monitor up</span>
                        </span>
                    </label>
"""
    message_rows = []
    for row in available_messages or []:
        message_id = str(row.get("messageid") or "").strip()
        if not message_id:
            continue
        label = str(row.get("name") or "").strip() or f"Message {message_id}"
        checked = " checked" if message_id in state["message_ids"] else ""
        message_rows.append(
            f"""                        <label class="md-checkbox-container">
                            <input type="checkbox" class="message-expiration-specific" name="expiration_message_ids[]" value="{h(message_id)}" onclick="messageExpirationSelectSpecific(this)" onchange="syncMessageExpiration()"{checked}>
                            <span class="md-checkmark"></span>
                            <span class="message-expiration-text">
                                <span class="message-expiration-title">{h(label)}</span>
                                <span class="message-expiration-message-meta">Message {h(message_id)}</span>
                            </span>
                        </label>"""
        )
    if not message_rows:
        message_rows.append('<div class="help-text" style="margin:0;">No other messages are available yet.</div>')
    return f"""            <div class="form-group">
                <label class="main-label" for="messageExpirationImmediate">Expiration</label>
                <input type="hidden" name="expires" id="expires" value="{h(serialize_message_expiration(
                    immediate=state["immediate"],
                    manual=state["manual"],
                    after_enabled=state["after_enabled"],
                    after_minutes=state["after_minutes"],
                    when_message=state["when_message"],
                    any_message=state["any_message"],
                    message_ids=sorted(state["message_ids"]),
                    on_up=state.get("on_up") and include_on_up,
                ))}">
                <div class="message-expiration-list">
                    <label class="md-checkbox-container">
                        <input type="checkbox" id="messageExpirationImmediate" name="expiration_immediately" value="1" onchange="syncMessageExpiration()"{immediate_checked}>
                        <span class="md-checkmark"></span>
                        <span class="message-expiration-text">
                            <span class="message-expiration-title">Immediately</span>
                        </span>
                    </label>
{on_up_html}                    <label class="md-checkbox-container">
                        <input type="checkbox" id="messageExpirationManual" name="expiration_manual" value="1" onchange="syncMessageExpiration()"{manual_checked}>
                        <span class="md-checkmark"></span>
                        <span class="message-expiration-text">
                            <span class="message-expiration-title">Manually</span>
                        </span>
                    </label>
                    <div>
                        <label class="md-checkbox-container">
                            <input type="checkbox" id="messageExpirationAfterEnabled" name="expiration_after_enabled" value="1" onchange="syncMessageExpiration()"{after_checked}>
                            <span class="md-checkmark"></span>
                            <span class="message-expiration-text">
                                <span class="message-expiration-title">After</span>
                            </span>
                        </label>
                        <div class="message-expiration-detail">
                            <div class="message-expiration-inline">
                                <input type="number" id="messageExpirationAfterMinutes" name="expiration_after_minutes" min="1" step="1" class="form-control" value="{h(state['after_minutes'])}" oninput="syncMessageExpiration()">
                                <span>minutes</span>
                            </div>
                        </div>
                    </div>
                    <div>
                        <label class="md-checkbox-container">
                            <input type="checkbox" id="messageExpirationWhenMessage" name="expiration_when_message" value="1" onchange="toggleMessageExpirationWhenMessage()"{when_checked}>
                            <span class="md-checkmark"></span>
                            <span class="message-expiration-text">
                                <span class="message-expiration-title">When another message is sent</span>
                            </span>
                        </label>
                        <div id="messageExpirationMessagesPanel" class="message-expiration-panel">
                            <div class="message-expiration-message-list">
                                <label class="md-checkbox-container">
                                    <input type="checkbox" id="messageExpirationAnyMessage" name="expiration_any_message" value="1" onchange="syncMessageExpiration()"{any_checked}>
                                    <span class="md-checkmark"></span>
                                    <span class="message-expiration-text">
                                        <span class="message-expiration-title">Any message</span>
                                    </span>
                                </label>
{chr(10).join(message_rows)}
                            </div>
                        </div>
                    </div>
                </div>
            </div>
"""


def message_expiration_from_form(form):
    return serialize_message_expiration(
        immediate=bool(form.get("expiration_immediately")),
        manual=bool(form.get("expiration_manual")),
        after_enabled=bool(form.get("expiration_after_enabled")),
        after_minutes=form.get("expiration_after_minutes", ""),
        when_message=bool(form.get("expiration_when_message")),
        any_message=bool(form.get("expiration_any_message")),
        message_ids=form.getlist("expiration_message_ids[]"),
        on_up=bool(form.get("expiration_on_up")),
    )


def message_icon_asset_metadata(path, *, image=False):
    name = path.name
    ext = path.suffix.lower().lstrip(".")
    preview_kind = "file"
    metadata = None
    if ext in {"png", "jpg", "bmp"}:
        preview_kind = "image"
        try:
            metadata = raster_image_metadata(path.read_bytes())
        except OSError:
            pass
        if metadata and metadata["format"].lower() != ext:
            metadata = None
    elif ext in {"wav", "mp3", "ogg"}:
        preview_kind = "audio"
    elif ext == "txt":
        preview_kind = "text"
    supported = False
    reason = "Unsupported format"
    transparent = False
    meta_text = ""
    if metadata is not None:
        width = int(metadata.get("width") or 0)
        height = int(metadata.get("height") or 0)
        transparent = bool(metadata.get("transparent"))
        format_name = metadata.get("format") or ext.upper()
        meta_text = f"{width}x{height} - {format_name}"
        max_width = MESSAGE_IMAGE_WIDTH if image else MESSAGE_ICON_MAX_DIMENSION
        max_height = MESSAGE_IMAGE_HEIGHT if image else MESSAGE_ICON_MAX_DIMENSION
        if 0 < width <= max_width and 0 < height <= max_height:
            supported = True
            reason = ""
        else:
            reason = f"Image must fit within {max_width}x{max_height} pixels"
    elif preview_kind == "audio":
        meta_text = "Audio asset"
    elif preview_kind == "text":
        meta_text = "Text asset"
    else:
        meta_text = "Unsupported asset"
    return {
        "name": name,
        "preview_kind": preview_kind,
        "preview_url": "/assets/?raw=" + urlencode({"": name})[1:],
        "supported": supported,
        "reason": reason,
        "transparent": transparent,
        "meta_text": meta_text,
        "status_text": "Selectable" if supported else reason,
    }


def _asset_picker_user():
    user = current_user()
    return user if isinstance(user, dict) else None


def _visible_asset_files():
    return visible_asset_paths_for_user(_asset_picker_user())


def resolve_message_image_value(raw_value, current_value=""):
    value = str(raw_value or "").strip()
    if value == str(current_value or "").strip():
        return value
    if any(char in value for char in "/\\:"):
        raise RuntimeError("Select an image from Assets.")
    return resolve_message_icon_value(value, image=True)


def resolve_message_icon_value(raw_value, current_value="", *, image=False):
    selected = asset_filename(raw_value)
    if not selected:
        return ""
    current = asset_filename(current_value)
    try:
        path = asset_path(selected)
    except Exception:
        if current and selected.lower() == current.lower():
            return current_value or selected
        raise RuntimeError("Unsupported format")
    if not path.is_file():
        if current and path.name.lower() == current.lower():
            return current_value or path.name
        raise RuntimeError("Unsupported format")
    user = _asset_picker_user()
    if not user_can_access_asset(user, path.name):
        if current and path.name.lower() == current.lower():
            return current_value or path.name
        raise RuntimeError("Asset unavailable")
    metadata = message_icon_asset_metadata(Path(path), image=image)
    if metadata.get("supported"):
        return path.name
    if current and path.name.lower() == current.lower():
        return path.name
    raise RuntimeError(metadata.get("reason") or "Unsupported format")


def _message_icon_summary(current_value):
    user = _asset_picker_user()
    selected_name = asset_filename(current_value)
    selected_meta = None
    options = []
    try:
        selected_path = asset_path(selected_name) if selected_name else None
    except Exception:
        selected_path = None
    canonical_selected = selected_path.name if selected_path and selected_path.is_file() else selected_name
    for path in _visible_asset_files():
        item = message_icon_asset_metadata(path)
        item["selected"] = bool(canonical_selected) and path.name.lower() == canonical_selected.lower()
        if item["selected"]:
            selected_meta = item
        options.append(item)
    if selected_meta is None and selected_name:
        if selected_path and selected_path.is_file():
            selected_meta = message_icon_asset_metadata(Path(selected_path))
            if user is not None and not user_can_access_asset(user, selected_path.name):
                selected_meta["preview_url"] = (
                    asset_inline_image_data_url(selected_path)
                    if selected_meta.get("preview_kind") == "image" and not low_data_mode_enabled()
                    else ""
                )
            selected_meta["selected"] = True
        else:
            selected_meta = {
                "name": selected_name,
                "preview_kind": "missing",
                "preview_url": "",
                "supported": False,
                "reason": "Unsupported format",
                "transparent": False,
                "meta_text": "Asset not found",
                "status_text": "Unsupported format",
                "selected": True,
            }
    return canonical_selected, selected_meta, options


def _message_icon_preview_html(meta, *, picker=False):
    if meta and meta.get("preview_kind") == "image" and meta.get("preview_url"):
        image = f'<img src="{h(meta["preview_url"])}" alt="{h(meta.get("name") or "Selected icon")}">'
        return media_preview_html(image, picker=picker)
    if meta and meta.get("preview_kind") == "audio":
        return '<i class="fa-solid fa-music"></i>'
    if meta and meta.get("preview_kind") == "text":
        return '<i class="fa-solid fa-file-lines"></i>'
    if meta and meta.get("preview_kind") == "missing":
        return '<i class="fa-solid fa-triangle-exclamation"></i>'
    return '<i class="fa-solid fa-image"></i>'


def message_icon_field_html(current_value="", *, public=False):
    prefix = "public_" if public else ""
    label = "Public Icon" if public else "Icon"
    empty = "Inherit from main" if public else "No icon selected"
    public_arg = "true" if public else "false"
    selected_name, selected_meta, options = _message_icon_summary(current_value)
    note_open = bool(selected_meta and selected_name and selected_meta.get("preview_kind") == "image" and not selected_meta.get("transparent"))
    preview_kind = selected_meta.get("preview_kind") if selected_meta else "empty"
    preview_url = selected_meta.get("preview_url") if selected_meta else ""
    meta_text = selected_meta.get("meta_text") if selected_meta else ""
    asset_cards = []
    for item in options:
        classes = ["message-icon-asset-card"]
        if item.get("selected"):
            classes.append("selected")
        if not item.get("supported"):
            classes.append("unsupported")
        asset_cards.append(
            f"""                    <button type="button" class="{' '.join(classes)}" data-name="{h(item['name'])}" data-url="{h(item.get('preview_url') or '')}" data-supported="{'1' if item.get('supported') else '0'}" data-reason="{h(item.get('reason') or '')}" data-transparent="{'1' if item.get('transparent') else '0'}" data-preview-kind="{h(item.get('preview_kind') or 'file')}" data-meta="{h(item.get('meta_text') or '')}" onclick="{REVEAL_PICKER_PREVIEW}chooseMessageIconAsset(this)">
                        <div class="message-icon-asset-preview">{_message_icon_preview_html(item, picker=True)}</div>
                        <div class="message-icon-asset-info">
                            <div class="message-icon-asset-name" title="{h(item['name'])}">{h(item['name'])}</div>
                            <div class="message-icon-asset-meta">{h(item.get('meta_text') or '')}</div>
                            <div class="message-icon-asset-status">{h(item.get('status_text') or '')}</div>
                        </div>
                    </button>"""
        )
    picker_body = (
        "\n".join(asset_cards)
        if asset_cards
        else '<div class="message-icon-picker-empty">No assets are stored on the server yet.</div>'
    )
    picker = f"""
                <div id="messageIconPickerBackdrop" class="message-icon-picker-backdrop" onclick="closeMessageIconPicker()"></div>
                <div id="messageIconPickerModal" class="message-icon-picker-modal" role="dialog" aria-modal="true" aria-labelledby="messageIconPickerTitle">
                    <div class="message-icon-picker-header">
                        <h2 id="messageIconPickerTitle">Select Icon</h2>
                        <button type="button" class="message-icon-picker-close" onclick="closeMessageIconPicker()" aria-label="Close">&times;</button>
                    </div>
                    <div class="message-icon-picker-body">
                        <div class="message-icon-picker-grid">
{picker_body}
                        </div>
                    </div>
                </div>
"""
    return f"""            <div class="form-group">
                <label class="main-label" for="{prefix}messageIconValue">{label}</label>
                <p class="help-text">Max: 1080x1080px</p>
                <input type="hidden" name="{prefix}icon" id="{prefix}messageIconValue" value="{h(selected_name or '')}" data-url="{h(preview_url or '')}" data-transparent="{'1' if selected_meta and selected_meta.get('transparent') else '0'}" data-preview-kind="{h(preview_kind)}" data-meta="{h(meta_text)}">
                <div class="message-icon-selection">
                    <div class="message-icon-summary">
                        <div id="{prefix}messageIconPreview" class="message-icon-preview">{_message_icon_preview_html(selected_meta)}</div>
                        <div class="message-icon-text">
                            <div id="{prefix}messageIconName" class="message-icon-name">{h(selected_meta.get("name") if selected_meta else empty)}</div>
                            <div id="{prefix}messageIconMeta" class="message-icon-meta">{h(meta_text)}</div>
                        </div>
                    </div>
                    <div class="message-icon-actions">
                        <button type="button" class="btn-primary" onclick="openMessageIconPicker({public_arg})">Select Icon</button>
                        <button type="button" class="message-icon-clear" id="{prefix}messageIconClear" onclick="clearMessageIconSelection({public_arg})"{" disabled" if not selected_name else ""}>Clear</button>
                    </div>
                </div>
                <div id="{prefix}messageIconTransparencyNote" class="message-icon-note{' open' if note_open else ''}">This icon is not tranpsernt. It's recommended to sue transpernt icons.</div>
{picker if not public else ""}
            </div>
"""


def _audio_tts_voice_map_json(voices):
    payload = {
        voice["id"]: {
            "id": voice.get("id") or "",
            "engine": voice.get("engine") or "",
            "engine_label": voice.get("engine_label") or "",
            "voice": voice.get("voice") or "",
            "voice_label": voice.get("voice_label") or "",
            "display_name": voice.get("display_name") or "",
            "model_path": voice.get("model_path") or "",
            "config_path": voice.get("config_path") or "",
            "sample_rate": int(voice.get("sample_rate") or 0),
        }
        for voice in voices
    }
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


def _audio_tts_voice_name(engine, label):
    engine_name = str(engine or "").strip().lower()
    voice_label = str(label or "").strip() or "Voice"
    if engine_name == "google" and not voice_label.lower().startswith("google "):
        return "Google " + voice_label
    return voice_label


def _audio_tts_voice_options_html(voices):
    if not voices:
        return '<option value="">No TTS voices available</option>'
    options = []
    for voice in voices:
        prefix = "Cloud: " if str(voice.get("engine") or "").strip().lower() == "google" else "Local: "
        label = prefix + _audio_tts_voice_name(
            voice.get("engine"),
            voice.get('display_name') or voice.get('voice_label') or voice.get('voice') or '',
        )
        options.append(f'<option value="{h(voice.get("id") or "")}">{h(label)}</option>')
    return "".join(options)


def _audio_picker_options():
    options = []
    for path in _visible_asset_files():
        item = dict(message_icon_asset_metadata(path))
        is_audio = item.get("preview_kind") == "audio"
        item["supported"] = is_audio
        item["reason"] = "" if is_audio else "Audio files only"
        item["status_text"] = "Selectable" if is_audio else "Audio files only"
        options.append(item)
    return options


def message_image_field_html(current_value="", *, public=False):
    prefix = "public_" if public else ""
    label = "Public Image" if public else "Image"
    empty = "Inherit from main" if public else "No image selected"
    public_arg = "true" if public else "false"
    items = []
    selected_name = str(current_value or "").strip()
    preview = None
    for path in _visible_asset_files():
        item = message_icon_asset_metadata(path, image=True)
        if item["preview_kind"] != "image":
            continue
        if item["name"] == selected_name:
            preview = item
        items.append(_audio_file_picker_item_html(item, "chooseMessageImageAsset"))
    cards = "".join(items) or '<p class="message-icon-picker-empty">No image assets are available.</p>'
    picker = f"""
                <div id="messageImagePickerBackdrop" class="message-icon-picker-backdrop" onclick="toggleMessageImagePicker(false)"></div>
                <div id="messageImagePickerModal" class="message-icon-picker-modal" role="dialog" aria-modal="true" aria-labelledby="messageImagePickerTitle">
                    <div class="message-icon-picker-header">
                        <h2 id="messageImagePickerTitle">Select Image</h2>
                        <button type="button" class="message-icon-picker-close" onclick="toggleMessageImagePicker(false)" aria-label="Close">&times;</button>
                    </div>
                    <div class="message-icon-picker-body"><div class="message-icon-picker-grid">{cards}</div></div>
                </div>
"""
    return f"""
            <div class="form-group">
                <label class="main-label">{label}</label>
                <p class="help-text">Select an image up to 1920 × 1080 pixels.</p>
                <input type="hidden" name="{prefix}image" id="{prefix}messageImageValue" value="{h(selected_name)}">
                <div class="message-icon-selection">
                    <div class="message-icon-summary">
                        <div id="{prefix}messageImagePreview" class="message-icon-preview">{_message_icon_preview_html(preview)}</div>
                        <div class="message-icon-name" id="{prefix}messageImageName">{h(selected_name or empty)}</div>
                    </div>
                    <div class="message-icon-actions">
                        <button type="button" class="btn-primary" onclick="toggleMessageImagePicker(true, {public_arg})">Select Image</button>
                        <button type="button" class="message-icon-clear" onclick="setMessageImageSelection('', '', {public_arg})">Clear</button>
                    </div>
                </div>
{picker if not public else ""}
            </div>"""


def _audio_file_picker_item_html(item, select_handler="addAudioFileBlockFromPicker"):
    classes = ["message-icon-asset-card"]
    if not item.get("supported"):
        classes.append("unsupported")
    return f"""                    <button type="button" class="{' '.join(classes)}" data-name="{h(item['name'])}" data-supported="{'1' if item.get('supported') else '0'}" data-url="{h(item.get("preview_url") or "")}" onclick="{REVEAL_PICKER_PREVIEW}{select_handler}(this)">
                        <div class="message-icon-asset-preview">{_message_icon_preview_html(item, picker=True)}</div>
                        <div class="message-icon-asset-info">
                            <div class="message-icon-asset-name" title="{h(item['name'])}">{h(item['name'])}</div>
                            <div class="message-icon-asset-meta">{h(item.get('meta_text') or '')}</div>
                            <div class="message-icon-asset-status">{h(item.get('status_text') or '')}</div>
                        </div>
                    </button>"""


def _silence_block_html(value, milliseconds, unit):
    amount = f"{milliseconds / SILENCE_UNITS[unit]:.9f}".rstrip("0").rstrip(".")
    units = "".join(
        f'<option value="{name}" data-milliseconds="{factor}"'
        f'{" selected" if name == unit else ""}>{name.capitalize()}</option>'
        for name, factor in SILENCE_UNITS.items()
    )
    return f'''                    <div class="audio-block-item" draggable="true" ondragstart="audioBlockDragStart(event)" data-kind="silence" data-value="{h(value)}">
                        <div class="audio-block-grip"><i class="fa-solid fa-grip-lines"></i></div>
                        <div class="audio-block-content audio-silence-controls">
                            <span class="audio-block-label">Silence -</span>
                            <input type="number" class="form-control" aria-label="Silence duration" value="{amount}" required min="0" step="any" oninput="updateAudioSilenceBlock(this)">
                            <select class="form-control" aria-label="Silence duration unit" onchange="updateAudioSilenceBlock(this)">{units}</select>
                        </div>
                        <div class="audio-block-actions">
                            <button type="button" class="audio-block-row-button audio-block-delete" onclick="removeAudioBlock(this)" title="Delete silence" aria-label="Delete silence"><i class="fa-solid fa-trash"></i></button>
                        </div>
                        <input type="hidden" name="audio_files[]" value="{h(value)}">
                    </div>'''


def _audio_block_item_html(value, tts_voices, plugin_clips=None):
    silence = decode_silence_token(value)
    if silence:
        return _silence_block_html(value, *silence)
    payload = decode_tts_token(value)
    if payload:
        voice_id = tts_voice_id_for_payload(payload, tts_voices)
        voice_label = _audio_tts_voice_name(payload.get("engine"), payload.get("voice_label") or payload.get("voice") or "TTS")
        label = f"TTS - {voice_label}: {tts_preview_text(payload.get('text'), 72)}"
        edit_disabled = "" if voice_id else " disabled"
        return f"""                    <div class="audio-block-item" draggable="true" ondragstart="audioBlockDragStart(event)" data-kind="tts" data-value="{h(value)}" data-text="{h(payload.get("text") or "")}" data-engine="{h(payload.get("engine") or "")}" data-voice="{h(payload.get("voice") or "")}" data-voice-label="{h(voice_label)}" data-voice-id="{h(voice_id)}">
                        <div class="audio-block-grip"><i class="fa-solid fa-grip-lines"></i></div>
                        <div class="audio-block-content">
                            <span class="audio-block-label" title="{h(label)}">{h(label)}</span>
                        </div>
                        <div class="audio-block-actions">
                            <button type="button" class="audio-block-row-button" onclick="editAudioTtsBlock(this)" title="Edit TTS"{edit_disabled}><i class="fa-solid fa-pen"></i></button>
                            <button type="button" class="audio-block-row-button audio-block-delete" onclick="removeAudioBlock(this)" title="Delete"><i class="fa-solid fa-trash"></i></button>
                        </div>
                        <input type="hidden" name="audio_files[]" value="{h(value)}">
                    </div>"""
    file_name = str(value or "").strip()
    clip = (plugin_clips or {}).get(file_name)
    label = clip.label if clip else f"Asset - {file_name}"
    kind = "plugin" if clip else "file"
    return f"""                    <div class="audio-block-item" draggable="true" ondragstart="audioBlockDragStart(event)" data-kind="{kind}" data-value="{h(file_name)}">
                        <div class="audio-block-grip"><i class="fa-solid fa-grip-lines"></i></div>
                        <div class="audio-block-content">
                            <span class="audio-block-label" title="{h(label)}">{h(label)}</span>
                        </div>
                        <div class="audio-block-actions">
                            <button type="button" class="audio-block-row-button audio-block-delete" onclick="removeAudioBlock(this)" title="Delete"><i class="fa-solid fa-trash"></i></button>
                        </div>
                        <input type="hidden" name="audio_files[]" value="{h(file_name)}">
                    </div>"""


def audio_transfer_html(available_files, selected_files=None, *, offline_only=False, plugin_clips=None, addon="", public=False, shared=False):
    selected_files = selected_files or []
    tts_voices = available_tts_voices()
    if offline_only:
        tts_voices = [voice for voice in tts_voices if voice.get("engine") != "google"]
    selected_items = "\n".join(_audio_block_item_html(value, tts_voices, plugin_clips) for value in selected_files)
    field = "public_audio_files[]" if public else "audio_files[]"
    if public:
        selected_items = selected_items.replace('name="audio_files[]"', f'name="{field}"')
    picker_options = _audio_picker_options() if not shared else []
    if offline_only:
        allowed = set(available_files)
        picker_options = [item for item in picker_options if item["name"] in allowed]
    tts_help = "Install a local TTS voice to add speech" if offline_only and not tts_voices else "Add TTS"
    extra_controls = (
        f'<button type="button" class="audio-block-header-button" onclick="openAudioTtsModal(this)"'
        f'{"" if tts_voices else " disabled"} title="{tts_help}" aria-label="Add TTS"><i class="fa-solid fa-head-side-cough"></i></button>'
        '<button type="button" class="audio-block-header-button" onclick="addAudioSilenceBlock(this)" title="Add Silence" aria-label="Add Silence">'
        '<i class="fa-solid fa-volume-xmark" aria-hidden="true"></i></button>'
    )
    file_items = "\n".join(_audio_file_picker_item_html(item) for item in picker_options)
    picker_body = (
        f'<div class="message-icon-picker-grid">{file_items}</div>'
        if file_items
        else '<div class="message-icon-picker-empty">No assets are stored on the server yet.</div>'
    )
    dialogs = f"""
                <template id="audioSilenceTemplate">{_silence_block_html("silence/1000/seconds", 1000, "seconds")}</template>
                <script type="application/json" id="audioTtsVoiceMap">{_audio_tts_voice_map_json(tts_voices)}</script>
                <div id="audioFilePickerBackdrop" class="message-icon-picker-backdrop" onclick="closeAudioFilePicker()"></div>
                <div id="audioFilePickerModal" class="message-icon-picker-modal" role="dialog" aria-modal="true" aria-labelledby="audioFilePickerTitle">
                    <div class="message-icon-picker-header">
                        <h2 id="audioFilePickerTitle">Select Audio File</h2>
                        <button type="button" class="message-icon-picker-close" onclick="closeAudioFilePicker()" aria-label="Close">&times;</button>
                    </div>
                    <div class="message-icon-picker-body">
                        {picker_body}
                    </div>
                </div>
                <div id="audioTtsBackdrop" class="audio-block-modal-backdrop" onclick="closeAudioTtsModal()"></div>
                <div id="audioTtsModal" class="audio-block-modal" role="dialog" aria-modal="true" aria-labelledby="audioTtsModalTitle">
                    <div class="audio-block-modal-header">
                        <h2 id="audioTtsModalTitle">Add TTS</h2>
                        <button type="button" class="audio-block-modal-close" onclick="closeAudioTtsModal()" aria-label="Close">&times;</button>
                    </div>
                    <div class="audio-block-modal-body">
                        <div class="form-group" style="margin-bottom:18px; padding-bottom:18px;">
                            <div class="message-variable-wrap message-variable-wrap-long">
                                <textarea id="audioTtsText" class="form-control textarea-long" rows="6" wrap="soft" oninput="updateAudioTtsActionState()"></textarea>
                                <button type="button" class="message-variable-badge" onclick="openVariableGuide('audioTtsText')" title="Insert Variable">&#36;&#123;x&#125;</button>
                            </div>
                        </div>
                        <div>
                            <label class="main-label" for="audioTtsVoice">Voice</label>
                            <select id="audioTtsVoice" class="form-control" onchange="updateAudioTtsActionState()">{_audio_tts_voice_options_html(tts_voices)}</select>
                        </div>
                        <div id="audioTtsStatus" class="audio-block-status"></div>
                        <audio id="audioTtsPreviewPlayer" class="audio-tts-preview-player" controls preload="none" style="display:none;"></audio>
                    </div>
                    <div class="audio-block-modal-actions">
                        <button type="button" class="audio-block-secondary" onclick="closeAudioTtsModal()">Cancel</button>
                        <button type="button" class="audio-block-secondary" id="audioTtsTestButton" onclick="testAudioTts()" disabled>Test</button>
                        <button type="button" class="btn-primary" id="audioTtsSaveButton" onclick="saveAudioTtsBlock()" disabled>Add TTS</button>
                    </div>
                </div>"""
    return f"""
                <div class="tl-panel">
                    <div class="tl-header audio-block-header">
                        <span class="audio-block-header-actions">
                            <button type="button" class="audio-block-header-button" onclick="openAudioFilePicker(this)" title="Add Audio File" aria-label="Add Audio File"><i class="fa-solid fa-file-audio"></i></button>
                            {extra_controls}
                            {addon}
                        </span>
                    </div>
                    <div id="{'publicAudioBlockList' if public else 'audioBlockList'}" data-field="{field}" class="tl-list audio-block-list" ondragover="allowAudioBlockDrop(event)" ondrop="dropAudioBlock(event)">
{selected_items}
                        <div class="audio-block-empty"{' hidden' if selected_files or not public else ''}>{'Inherit from main' if public else ''}</div>
                    </div>
                </div>
{dialogs if not shared else ""}"""


VENDOR_FIELD_PREFIX = "vendor_specific__"
VENDOR_RENDERER_NAMES = (
    "render_message_vendor_specific",
    "message_vendor_specific",
    "render_vendor_specific_message",
    "vendor_specific_fields",
)


def output_module_supports_vendor(module_info):
    if not module_info.get("enabled", True) or not module_info.get("can_load", True):
        return False
    if module_info.get("output_capable") is True:
        return True
    input_type = str(module_info.get("input_type") or "").lower()
    return "output" in input_type


def vendor_renderer_result(renderer, module_id, value, context):
    field_name = f"{VENDOR_FIELD_PREFIX}{module_id}"
    call_context = dict(context or {})
    call_context.update({"module": module_id, "value": value, "field_name": field_name})
    try:
        signature = inspect.signature(renderer)
    except (TypeError, ValueError):
        return renderer(value, field_name, call_context)
    parameters = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return renderer(value=value, field_name=field_name, module=module_id, context=call_context)
    if len(parameters) >= 3:
        return renderer(value, field_name, call_context)
    if len(parameters) == 2:
        return renderer(value, field_name)
    if len(parameters) == 1:
        return renderer(call_context)
    return renderer()


def normalize_vendor_renderer_payload(result, module_id):
    if result in (None, "", False):
        return None
    if isinstance(result, dict):
        child_sections = result.get("sections")
        if isinstance(child_sections, list):
            normalized = []
            for section in child_sections:
                if not isinstance(section, dict):
                    continue
                section_html = section.get("html") or section.get("body") or ""
                if section_html:
                    normalized.append({"title": section.get("title") or section.get("label") or module_id,
                                       "html": section_html})
            return {"sections": normalized}
        html = result.get("html") or result.get("body") or ""
        if result.get("script"):
            html += f"\n<script>{result.get('script')}</script>"
        title = result.get("title") or result.get("label") or module_id
        return {"title": title, "html": html}
    return {"title": module_id, "html": str(result)}


def vendor_specific_editor_html(current_vendor_specific="", message=None, context=None):
    from srv.web.app import endpoint_module_catalog
    import endpoints

    sections = []
    base_context = dict(context or {})
    if message is not None:
        base_context["message"] = message
    modules = endpoint_module_catalog(include_system=True)
    for module_id, module_info in modules.items():
        module_id = safe_module_key(module_id)
        if not module_id or not output_module_supports_vendor(module_info):
            continue
        try:
            web_mod = endpoints.load_endpoint_web_module(module_id, missing_ok=True)
        except Exception:
            web_mod = None
        if web_mod is None:
            continue
        renderer = next((getattr(web_mod, name, None) for name in VENDOR_RENDERER_NAMES if callable(getattr(web_mod, name, None))), None)
        if renderer is None:
            continue
        value = parse_vendor_specific(current_vendor_specific).get(module_id, "")
        result = normalize_vendor_renderer_payload(vendor_renderer_result(renderer, module_id, value, base_context), module_id)
        if not result:
            continue
        rendered_sections = result.get("sections") or [result]
        for rendered in rendered_sections:
            if not rendered.get("html"):
                continue
            title = rendered.get("title") or module_info.get("name") or module_id
            sections.append(
                f"""<details class="vendor-module">
                    <summary>{h(title)}</summary>
                    <div class="vendor-module-body">{rendered["html"]}</div>
                </details>"""
            )
    if not sections:
        return ""
    return f"""
            <div class="form-group">
                <div class="vendor-specific-card">
                    <h2>Vendor Specific</h2>
                    {''.join(sections)}
                </div>
            </div>"""


def vendor_specific_from_form(form, existing=""):
    values = parse_vendor_specific(existing)
    touched = False
    nested = {}
    for key in form.keys():
        if not str(key).startswith(VENDOR_FIELD_PREFIX):
            continue
        suffix = str(key)[len(VENDOR_FIELD_PREFIX):]
        if "__" in suffix:
            module_id, field_name = suffix.split("__", 1)
            module_id = safe_module_key(module_id)
            if not module_id or not field_name:
                continue
            touched = True
            nested.setdefault(module_id, {})[field_name] = form.get(key, "")
            continue
        module_id = safe_module_key(suffix)
        if not module_id:
            continue
        touched = True
        value = form.get(key, "")
        if value in (None, ""):
            values.pop(module_id, None)
        else:
            values[module_id] = value
    for module_id, module_values in nested.items():
        clean = {name: value for name, value in module_values.items() if value not in (None, "")}
        if clean:
            values[module_id] = clean
        else:
            values.pop(module_id, None)
    return serialize_vendor_specific(values) if touched else (existing or "")
