"""Navigation shared by the Server Settings and User Settings pages."""

from srv.web.app import h


SETTINGS_TAB_STYLE = r"""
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
@media(max-width:767px){
    .settings-tabs { margin-bottom:16px; }
    .settings-tab { padding:0 14px; }
}
@media(prefers-color-scheme:dark){
.settings-tabs { border-bottom-color:#444; }
.settings-tab, .settings-tabs .settings-tab-arrow { color:#BBB; }
}
"""

SETTINGS_TAB_SCRIPT = r"""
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
"""


def settings_tab_link(href, label, icon, active, *, onclick=""):
    active_class = " active" if active else ""
    current = ' aria-current="page"' if active else ""
    click = f' onclick="{h(onclick)}"' if onclick else ""
    return (
        f'<a href="{h(href)}" class="settings-tab{active_class}"{current}{click}>'
        f'<i class="fa-solid fa-{h(icon)}" aria-hidden="true"></i><span>{h(label)}</span></a>'
    )


def render_settings_tabs(label, links):
    return f"""<nav class="settings-tabs" aria-label="{h(label)}">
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
