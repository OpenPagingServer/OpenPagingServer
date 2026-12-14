"""Form and dialog styles shared with Server Settings."""

SETTINGS_CONTROL_STYLE = """
.info-row { display:flex; justify-content:space-between; padding:10px 0; border-bottom:1px solid #f0f0f0; align-items: center; }
.info-row:last-child { border-bottom:none; }
.info-label { font-weight:500; color:#555; }
.login-settings input:is([type="text"], [type="password"], [type="number"], [type="email"], [type="url"]), .login-settings select, .login-settings textarea { width:100%; padding:10px; border-radius:6px; border:1px solid #CCC; font-family:inherit; font-size:14px; box-sizing:border-box; }
.login-settings textarea { resize:vertical; min-height:80px; }
.login-settings input:disabled, .login-settings select:disabled, .login-settings textarea:disabled { background:rgba(0,0,0,0.05); color:#999; cursor:not-allowed; }
.md-checkbox-container { display:flex; align-items:center; position:relative; cursor:pointer; font-size:14px; font-weight:500; color:#555; user-select:none; gap:12px; }
.md-checkbox-container input { position:absolute; opacity:0; cursor:pointer; height:0; width:0; }
.md-checkmark { position:relative; display:inline-block; flex:0 0 auto; height:20px; width:20px; background:#FFF; border:2px solid #5f6368; border-radius:2px; transition:all 0.2s; }
.md-checkbox-container:hover input ~ .md-checkmark { border-color:#202124; }
.md-checkbox-container input:checked ~ .md-checkmark { background:var(--ops-accent); border-color:var(--ops-accent); }
.md-checkmark:after { content:""; position:absolute; display:none; left:6px; top:2px; width:4px; height:10px; border:solid #FFF; border-width:0 2px 2px 0; transform:rotate(45deg); }
.md-checkbox-container input:checked ~ .md-checkmark:after { display:block; }
.md-checkbox-text { flex:1 1 auto; min-width:0; }
@media(prefers-color-scheme:dark){
.info-label { color:#BBB; }
.info-row { border-bottom-color:#333; }
.switch input:checked + .slider { background-color:rgba(200,101,76,.28); }
input:checked + .slider:before { background-color:var(--ops-accent); }
.login-settings input:is([type="text"], [type="password"], [type="number"], [type="email"], [type="url"]), .login-settings select, .login-settings textarea { background:#1E1E1E; border:1px solid #444; color:#E0E0E0; }
.login-settings input:disabled, .login-settings select:disabled, .login-settings textarea:disabled { background:#2A2A2A; color:#777; }
.md-checkbox-container { color:#BBB; }
.md-checkmark { border-color:#9AA0A6; background:#1E1E1E; }
.md-checkbox-container:hover input ~ .md-checkmark { border-color:#E8EAED; }
.md-checkbox-container input:checked ~ .md-checkmark { background:var(--ops-accent); border-color:var(--ops-accent); }
.md-checkmark:after { border-color:#1E1E1E; }
}
"""

SETTINGS_DIALOG_STYLE = """
.mg-modal { width:min(680px, 100%); background:#FFF; border-radius:18px; box-shadow:0 24px 60px rgba(0,0,0,0.25); }
.mg-modal.small { width:min(520px, 100%); }
.mg-modal-header { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:22px 22px 0 22px; }
.mg-modal-header h3 { margin:0; font-weight:500; color:var(--ops-accent); }
.mg-modal-body { padding:18px 22px 22px 22px; }
.mg-modal-actions { display:flex; justify-content:flex-end; gap:10px; padding:0 22px 22px 22px; flex-wrap:wrap; }
.mg-text-button, .mg-filled-button { border:none; border-radius:999px; padding:10px 16px; font-size:14px; cursor:pointer; }
.mg-text-button { background:#E8EEF5; color:#202124; }
.mg-filled-button { background:var(--ops-accent); color:#FFF; }
@media(max-width:767px){
.mg-modal-header { padding:18px 18px 0 18px; }
.mg-modal-body { padding:16px 18px 18px 18px; }
.mg-modal-actions { padding:0 18px 18px 18px; }
}
@media(prefers-color-scheme:dark){
.mg-modal { background:#1E1E1E; }
.mg-modal-header h3 { color:var(--ops-accent); }
.mg-text-button { background:#333; color:#E0E0E0; }
}
"""
