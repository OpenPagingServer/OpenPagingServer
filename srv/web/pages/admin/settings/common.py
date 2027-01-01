
from srv.web.app import demo_mode_enabled, h, legacy_page
from srv.web.pages.settings_controls import SETTINGS_CONTROL_STYLE


def clock_settings_available():
    try:
        import ntpd
        from srv import system_clock
    except ImportError:
        return False
    return ntpd.available() or bool(system_clock.host_clock().get("Timezone"))

SETTINGS_STYLE = r"""
body, html { margin:0; padding:0; font-family:var(--ops-ui-font, "Tahoma",sans-serif); font-weight:300; background-color:#FFF; height:100%; }
strong { font-weight:700; }
#sidebar { width:220px; background-color:var(--ops-accent); color:#FFF; height:100vh; position:fixed; top:0; left:0; display:flex; flex-direction:column; box-shadow:2px 0 8px rgba(0,0,0,0.2); transition:transform 0.3s ease; z-index:1200; }
@media (max-width:767px){ #sidebar{ transform:translateX(-100%); } #sidebar.open{ transform:translateX(0); } }
#sidebar h2 { text-align:center; padding:20px 0; margin:0; font-weight:500; background-color:var(--ops-accent-hover); font-size:1.2em; color:#FFF; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#FFF; padding:12px 20px; display:block; border-bottom:1px solid rgba(255,255,255,0.1); text-decoration:none; transition:background 0.3s; font-size:0.9em; text-align:left; box-sizing:border-box; }
#sidebar a i,.logout-btn i,.logout-btn-mobile i,.admin-only i { margin-right:8px; width:20px; }
#sidebar a:hover,#sidebar a.active{ background-color:var(--ops-accent-hover); }
.logout-btn{ background-color:#C62828; border:none; cursor:pointer; margin-top:auto; transition:background-color 0.3s; }
.logout-btn:hover{ background-color:#B71C1C; }
.logout-btn:active{ background-color:#A51B1B; }
.logout-btn-mobile{ background-color:#C62828; border:none; cursor:pointer; transition:background-color 0.3s; display:none; }
.logout-btn-mobile:hover{ background-color:#B71C1C; }
@media(max-width:767px){ .logout-btn{ display:none; } .logout-btn-mobile{ display:block; } }
#mobile-header{ display:flex; background-color:var(--ops-accent-hover); color:#FFF; padding:calc(12px + env(safe-area-inset-top)) 16px 12px 16px; align-items:center; justify-content:space-between; position:fixed; top:0; left:0; right:0; z-index:1100; }
#mobile-header h2{ margin:0; font-size:1.1em; font-weight:400; color:#FFF; }
#mobile-header .hamburger{ font-size:1.5em; cursor:pointer; }
#overlay{ display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.3); z-index:900; }
#overlay.active{ display:block; }
#content{ margin-left:220px; padding:24px; height:100vh; overflow-y:auto; width:calc(100% - 220px); box-sizing:border-box; transition:margin-left 0.3s ease; }
@media(max-width:767px){ #content{ margin-left:0; width:100%; padding-top:70px; } }
#content h2{ color:var(--ops-accent); margin-bottom:16px; font-weight:400; }
#content h1{ font-weight:400; }
.info-card{ background:#FFF; padding:16px; border:1px solid #EEE; border-radius:8px; box-shadow:0 2px 4px rgba(0,0,0,0.1); margin-bottom:16px; }
.info-description { display:block; margin-top:4px; color:#777; font-size:0.88em; font-weight:300; line-height:1.35; }
.info-description a { color:var(--ops-accent); text-decoration:none; }
.info-description a:hover { text-decoration:underline; }
.tabs-container { margin-bottom: 20px; border-bottom: 1px solid #DDD; }
.tab-link { padding: 10px 20px; cursor: pointer; border: 1px solid transparent; border-bottom: none; border-radius: 5px 5px 0 0; background: #f5f5f5; color: #555; transition: 0.3s; text-decoration: none; }
.tab-link.active { background: var(--ops-accent); color: #FFF; border-color: var(--ops-accent); }
.settings-tabs { display:flex; align-items:stretch; min-width:0; margin-bottom:20px; border-bottom:1px solid #DDD; }
.settings-tab-scroll { flex:1 1 auto; min-width:0; overflow-x:auto; scrollbar-width:none; }
.settings-tab-scroll::-webkit-scrollbar { display:none; }
.settings-tab-list { display:flex; width:max-content; }
.settings-tab {
    display:inline-flex; align-items:center; justify-content:center; gap:9px;
    flex:none; min-height:48px; box-sizing:border-box; padding:0 18px;
    border-bottom:3px solid transparent; color:#555; text-decoration:none;
    white-space:nowrap; font-size:0.875rem; font-weight:500; letter-spacing:0.035em;
    text-transform:uppercase; transition:background-color .15s, color .15s;
}
.settings-tab i { font-size:1rem; }
.settings-tab:hover { background:rgba(127,127,127,.09); color:var(--ops-accent); text-decoration:none; }
.settings-tab.active { color:var(--ops-accent); border-bottom-color:var(--ops-accent); }
.settings-tabs .settings-tab-arrow {
    display:flex; align-items:center; justify-content:center; flex:0 0 40px;
    padding:0; border:0; border-radius:0; background:transparent; color:#555;
}
.settings-tabs .settings-tab-arrow[hidden] { display:none; }
.settings-tabs .settings-tab-arrow:hover:not(:disabled) { background:rgba(127,127,127,.09); color:var(--ops-accent); }
.settings-tabs .settings-tab-arrow:disabled { opacity:.3; cursor:default; }
.settings-tab:focus-visible, .settings-tab-arrow:focus-visible { outline:2px solid var(--ops-accent); outline-offset:-3px; }
.tab-content { display: none; }
.tab-content.active { display: block; }
.login-settings button:where(:not(.message-audio-fields *)) { background:var(--ops-accent); color:#FFF; border:none; padding:10px 16px; border-radius:6px; font-size:14px; cursor:pointer; }
.login-settings button:where(:not(.message-audio-fields *)):hover { background:var(--ops-accent-hover); }
.login-settings h4 { margin: 0 0 4px 0; font-weight: 500; font-size: 1.1em; }
.login-settings p { margin: 0 0 12px 0; font-size: 0.9em; color: #666; }
.port-error-text { color: #F44336; font-size: 0.8em; margin-top: 4px; display: none; }
.invalid-port { border-color: #F44336 !important; background-color: rgba(244, 67, 54, 0.05) !important; }
.server-image { width:300px; height:auto; margin:0 auto 24px auto; display:block; border-radius:12px; }
.save-status { margin-left: 10px; font-size: 0.85em; transition: opacity 0.5s; }
.email-settings fieldset { min-width:0; margin:0; padding:0; border:0; }
.email-settings .email-field { flex-direction:column; align-items:stretch; gap:8px; }
.email-settings .email-toggle { gap:16px; }
.email-settings .email-toggle .switch { flex:none; }
.email-settings .switch input:focus-visible + .slider { outline:2px solid var(--ops-accent); outline-offset:3px; }
@media(max-width:767px){
    .tabs-container { border-bottom:0; margin-bottom:16px; }
    .settings-tabs { margin-bottom:16px; }
    .settings-tab { padding:0 14px; }
}
@media(min-width:768px){ #mobile-header{ display:none; } }
@media(prefers-color-scheme:dark){
body,html{ background-color:#121212; color:#E0E0E0; }
#sidebar{ background-color:#424242; }
#sidebar h2{ background-color:#303030; color:#FFF; }
#sidebar a,.logout-btn,.logout-btn-mobile,.admin-only{ color:#E0E0E0; }
#sidebar a.active,#sidebar a:hover{ background-color:#505050; }
#mobile-header{ background-color:#424242; }
#mobile-header h2{ color:#FFF; }
#content{ background-color:#121212; }
.info-card{ border:1px solid #333; background-color:#1E1E1E; }
h2,h3,h4{ color:var(--ops-accent); }
.info-description { color:#999; }
.info-description a { color:var(--ops-accent); }
.tabs-container { border-bottom-color: #333; }
.tab-link { background: #333; color: #BBB; }
.tab-link.active { background:var(--ops-accent); color:#FFF; }
.settings-tabs { border-bottom-color:#444; }
.settings-tab, .settings-tabs .settings-tab-arrow { color:#BBB; }
.login-settings button:where(:not(.message-audio-fields *)) { background:var(--ops-accent); color:#FFF; }
.login-settings button:where(:not(.message-audio-fields *)):hover { background:var(--ops-accent-hover); }
.login-settings p { color: #AAA; }
.port-error-text { color: #ff5252; }
.invalid-port { border-color: #ff5252 !important; }
}
""" + SETTINGS_CONTROL_STYLE

SETTINGS_SCRIPT = r"""
document.addEventListener('DOMContentLoaded', function() {
    const nav = document.querySelector('.settings-tabs');
    if (!nav) return;
    const scroll = nav.querySelector('.settings-tab-scroll');
    const list = nav.querySelector('.settings-tab-list');
    const previous = nav.querySelector('.settings-tab-previous');
    const next = nav.querySelector('.settings-tab-next');
    const active = list.querySelector('[aria-current="page"]');

    function updateArrows() {
        const overflowing = list.offsetWidth > nav.clientWidth + 1;
        previous.hidden = next.hidden = !overflowing;
        previous.disabled = scroll.scrollLeft <= 1;
        next.disabled = scroll.scrollLeft + scroll.clientWidth >= scroll.scrollWidth - 1;
    }

    function revealActiveTab() {
        if (!active) return;
        const viewport = scroll.getBoundingClientRect();
        const tab = active.getBoundingClientRect();
        if (tab.left < viewport.left || tab.right > viewport.right) {
            scroll.scrollLeft += tab.left - viewport.left - (viewport.width - tab.width) / 2;
        }
    }

    function updateLayout() {
        updateArrows();
        revealActiveTab();
        updateArrows();
    }

    function scrollTabs(direction) {
        scroll.scrollBy({
            left: direction * Math.max(100, scroll.clientWidth * 0.8),
            behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
        });
    }

    previous.addEventListener('click', () => scrollTabs(-1));
    next.addEventListener('click', () => scrollTabs(1));
    scroll.addEventListener('scroll', updateArrows, { passive:true });
    updateLayout();
    if (window.ResizeObserver) {
        const observer = new ResizeObserver(updateLayout);
        observer.observe(nav);
        observer.observe(list);
    } else {
        window.addEventListener('resize', updateLayout);
    }
});

function blockDemoSettingsChange() {
    if (!document.querySelector('[data-demo-mode="1"]')) return false;
    if (window.openDemoModePopup) openDemoModePopup('settings');
    return true;
}

function preventDemoSettingsAction(event) {
    if (!blockDemoSettingsChange()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
}

document.addEventListener('click', function(event) {
    const control = event.target.closest?.('button, input, [data-demo-settings-action]');
    if (!control) return;
    if (control.hasAttribute('data-demo-settings-action') ||
        (control.form?.closest('[data-demo-mode="1"]') && ['submit', 'image'].includes(control.type))) {
        preventDemoSettingsAction(event);
    }
}, true);

document.addEventListener('submit', function(event) {
    if (event.target.closest('[data-demo-mode="1"]')) preventDemoSettingsAction(event);
}, true);

function postSettings(formId, buttonId, statusId, successText, reloadAfter) {
    const button = document.getElementById(buttonId);
    const status = document.getElementById(statusId);
    if (!button) return;
    button.addEventListener('click', function() {
        if (blockDemoSettingsChange()) return;
        const formData = new FormData(document.getElementById(formId));
        button.disabled = true;
        status.innerText = "Saving...";
        status.style.color = "inherit";
        fetch(window.location.href, {
            method: 'POST',
            body: formData,
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(response => response.json())
        .then(data => {
            if (data.status === 'success') {
                status.innerText = data.message || successText;
                status.style.color = "#4CAF50";
                if (reloadAfter) setTimeout(() => { location.reload(); }, 1000);
            } else {
                status.innerText = data.message || "Error saving settings.";
                status.style.color = "#F44336";
            }
        })
        .catch(() => {
            status.innerText = "Connection error.";
            status.style.color = "#F44336";
        })
        .finally(() => {
            button.disabled = false;
            setTimeout(() => { status.innerText = ""; }, 3000);
        });
    });
}
"""


def settings_tabs(active):
    demo = demo_mode_enabled()
    items = [
        ("general", "General", "gear", "/admin/settings/general"),
        ("polices", "Policies", "shield-halved", "/admin/settings/polices"),
        ("features", "Features", "puzzle-piece", "/admin/settings/features"),
        ("login", "Login", "right-to-bracket", "/admin/settings/login"),
        ("clock", "Clock", "clock", "/admin/settings/clock"),
        ("email", "Email", "envelope", "/admin/settings/email"),
        ("identity", "Identity", "id-card", "/admin/settings/identity"),
        ("sound-card", "Sound card", "volume-high", "/admin/settings/sound-card"),
        ("sip", "SIP", "phone", "/admin/settings/sip"),
        ("web", "Web", "globe", "/admin/settings/web"),
        ("api", "API", "code", "/admin/settings/api"),
        ("certificates", "Certificates", "certificate", "/admin/settings/certificates"),
        ("fonts", "Fonts", "font", "/admin/settings/fonts"),
        ("branding", "Branding", "palette", "/admin/settings/branding"),
        ("advanced", "Advanced", "sliders", "/admin/settings/advanced"),
        ("about", "About", "circle-info", "/admin/settings/about"),
    ]
    if not clock_settings_available():
        items = [item for item in items if item[0] != "clock"]
    links = []
    for key, label, icon, url in items:
        protected = demo and key == "certificates"
        href = "/dashboard?demomodal=settings" if protected else url
        active_class = " active" if key == active else ""
        current = ' aria-current="page"' if key == active else ""
        onclick = ' onclick="if(window.openDemoModePopup){openDemoModePopup(\'settings\');return false;}"' if protected else ""
        links.append(
            f'<a href="{h(href)}" class="settings-tab{active_class}"{current}{onclick}>'
            f'<i class="fa-solid fa-{h(icon)}" aria-hidden="true"></i><span>{h(label)}</span></a>'
        )
    return f"""    <h1>Settings</h1>
    <nav class="settings-tabs" aria-label="System settings">
        <button type="button" class="settings-tab-arrow settings-tab-previous" aria-label="Scroll settings tabs left" aria-controls="settings-tab-scroll" hidden>
            <i class="fa-solid fa-chevron-left" aria-hidden="true"></i>
        </button>
        <div class="settings-tab-scroll" id="settings-tab-scroll">
            <div class="settings-tab-list">{"".join(links)}</div>
        </div>
        <button type="button" class="settings-tab-arrow settings-tab-next" aria-label="Scroll settings tabs right" aria-controls="settings-tab-scroll" hidden>
            <i class="fa-solid fa-chevron-right" aria-hidden="true"></i>
        </button>
    </nav>"""


def settings_page(title, ctx, active, body, extra_script=""):
    demo_attr = ' data-demo-mode="1"' if demo_mode_enabled() else ""
    wrapped = f'<div{demo_attr}>{settings_tabs(active) + body}</div>'
    return legacy_page(title, ctx, "settings", SETTINGS_STYLE, wrapped, SETTINGS_SCRIPT + extra_script)
