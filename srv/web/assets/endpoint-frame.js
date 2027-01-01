(() => {
    const origin = window.location.origin;
    const content = document.getElementById('ops-endpoint-frame-content');
    if (content && window.parent !== window) {
        let scheduled = false;
        let lastHeight;
        function reportHeight() {
            if (scheduled) return;
            scheduled = true;
            requestAnimationFrame(() => {
                scheduled = false;
                const root = document.documentElement;
                if (root.style.overflow === 'hidden' || root.classList.contains('sm-modal-active')) return;
                const body = getComputedStyle(document.body);
                const bounds = content.getBoundingClientRect();
                const height = Math.ceil(
                    bounds.top + window.scrollY + Math.max(bounds.height, content.scrollHeight)
                    + parseFloat(body.paddingBottom) + parseFloat(body.marginBottom)
                );
                if (height !== lastHeight) {
                    lastHeight = height;
                    window.parent.postMessage({type: 'ops-frame-height', height}, origin);
                }
            });
        }
        new ResizeObserver(reportHeight).observe(content);
        const observer = new MutationObserver(reportHeight);
        observer.observe(document.body, {subtree: true, attributes: true, childList: true, characterData: true});
        observer.observe(document.documentElement, {attributes: true});
        window.addEventListener('resize', reportHeight);
        window.addEventListener('message', event => {
            if (event.source !== window.parent || event.origin !== origin || event.data?.type !== 'ops-frame-measure') return;
            lastHeight = undefined;
            reportHeight();
        });
        reportHeight();
    }

    const frame = document.querySelector('iframe[data-ops-endpoint-frame]');
    if (!frame) return;
    let heightLocked = false;
    let overlay;

    function applyHeight(height) {
        if (heightLocked || overlay || !Number.isFinite(height) || height <= 0) return;
        const next = `${Math.ceil(height)}px`;
        if (frame.style.height !== next) frame.style.height = next;
    }
    function measureFrame() {
        if (heightLocked || overlay) return;
        const child = frame.contentDocument;
        if (child?.body && !child.getElementById('ops-endpoint-frame-content')) {
            applyHeight(child.body.scrollHeight);
        }
        frame.contentWindow?.postMessage({type: 'ops-frame-measure'}, origin);
    }
    window.addEventListener('message', event => {
        if (event.source !== frame.contentWindow || event.origin !== origin || !event.data) return;
        switch (event.data.type) {
            case 'ops-endpoint-saved':
                window.location.replace('/admin/manage-endpoints');
                break;
            case 'ops-frame-height':
                applyHeight(event.data.height);
                break;
            case 'ops-frame-height-lock':
                heightLocked = true;
                break;
            case 'ops-frame-height-unlock':
                heightLocked = false;
                measureFrame();
                break;
            case 'sm-modal-overlay': {
                const host = frame.parentElement;
                const root = document.documentElement;
                if (event.data.open && !overlay) {
                    overlay = {style: frame.style.cssText, height: host.style.height, overflow: root.style.overflow};
                    host.style.height = `${host.offsetHeight}px`;
                    root.style.overflow = 'hidden';
                    Object.assign(frame.style, {
                        position: 'fixed', inset: '0 auto auto 0', width: '100vw', height: '100vh',
                        minHeight: '0', margin: '0', border: '0', borderRadius: '0',
                        background: 'transparent', zIndex: '2147483000'
                    });
                } else if (!event.data.open && overlay) {
                    frame.style.cssText = overlay.style;
                    host.style.height = overlay.height;
                    root.style.overflow = overlay.overflow;
                    overlay = undefined;
                    measureFrame();
                }
                break;
            }
        }
    });
    frame.addEventListener('load', measureFrame);
    measureFrame();
})();
