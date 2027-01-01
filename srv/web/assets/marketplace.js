const marketSlider = document.querySelector('[data-market-slideshow]');
const marketControls = marketSlider?.querySelector('.market-slide-controls');

if (marketControls) {
    const slides = [...marketSlider.querySelectorAll('[data-market-slide]')];
    const position = marketControls.querySelector('[data-market-position]');
    const toggle = marketControls.querySelector('[data-market-toggle]');
    let index = 0;
    let paused = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    function changeSlide(step) {
        slides[index].hidden = true;
        index = (index + step + slides.length) % slides.length;
        slides[index].hidden = false;
        position.textContent = `${index + 1} / ${slides.length}`;
    }

    marketControls.querySelectorAll('[data-market-step]').forEach(button => {
        button.addEventListener('click', () => changeSlide(Number(button.dataset.marketStep)));
    });
    toggle.addEventListener('click', () => {
        paused = !paused;
        toggle.textContent = paused ? 'Play' : 'Pause';
    });
    toggle.textContent = paused ? 'Play' : 'Pause';
    changeSlide(0);
    marketControls.hidden = false;
    window.setInterval(() => {
        if (!paused && !document.hidden && !marketSlider.matches(':hover, :focus-within')) {
            changeSlide(1);
        }
    }, 6000);
}

const marketForms = document.querySelectorAll('[data-market-install]');
const marketTransfer = document.querySelector('.market-transfer');

for (const form of marketForms) {
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const buttons = [...marketForms].map(entry => entry.querySelector('button[type="submit"]'));
        if (buttons.some(button => button.disabled)) return;

        const status = marketTransfer.querySelector('[role="status"]');
        const progress = marketTransfer.querySelector('progress');
        buttons.forEach(button => { button.disabled = true; });
        marketTransfer.hidden = false;
        status.classList.remove('market-error');
        progress.hidden = false;
        progress.removeAttribute('value');
        status.textContent = 'Connecting to Marketplace…';
        marketTransfer.scrollIntoView({block: 'nearest'});

        try {
            const response = await fetch(form.action, { method: 'POST', body: new FormData(form) });
            const contentType = response.headers.get('Content-Type') || '';
            if (!response.ok || !contentType.startsWith('application/x-ndjson') || !response.body) {
                const result = contentType.startsWith('application/json') ? await response.json() : {};
                throw new Error(result.error || 'Could not start the Marketplace installation.');
            }

            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let pending = '';
            while (true) {
                const { value, done } = await reader.read();
                if (done) break;
                pending += decoder.decode(value, { stream: true });
                const lines = pending.split('\n');
                pending = lines.pop();
                for (const line of lines) {
                    const update = JSON.parse(line);
                    if (update.redirect) {
                        window.location.assign(update.redirect);
                        return;
                    }
                    if (update.error) throw new Error(update.error);
                    status.textContent = update.status;
                    if (Number.isFinite(update.progress)) {
                        progress.max = 100;
                        progress.value = update.progress;
                    } else {
                        progress.removeAttribute('value');
                    }
                }
            }
            throw new Error('The Marketplace installation ended before it was complete.');
        } catch (error) {
            status.textContent = error.message || 'The Marketplace installation failed.';
            status.classList.add('market-error');
            progress.hidden = true;
            buttons.forEach(button => { button.disabled = false; });
        }
    });
}

const marketUpdateTemplate = document.getElementById('marketplace-update-banner');

async function refreshMarketplaceUpdates() {
    try {
        const response = await fetch('/admin/marketplace/update-summary', { cache: 'no-store' });
        if (!response.ok || !(response.headers.get('Content-Type') || '').startsWith('application/json')) return;
        const { plugins, modules } = await response.json();
        const count = Object.keys(modules).length;
        document.querySelectorAll('[data-market-module]').forEach(row => {
            const id = Object.hasOwn(modules, row.dataset.marketModule) && modules[row.dataset.marketModule];
            row.hidden = !id;
            if (id) row.querySelector('a').href = '/admin/marketplace?id=' + encodeURIComponent(id);
        });

        let banner = document.getElementById('marketplace-updates-notice');
        if (!plugins && !count) {
            banner?.remove();
        } else {
            if (!banner) {
                banner = marketUpdateTemplate.content.firstElementChild.cloneNode(true);
                banner.id = 'marketplace-updates-notice';
                let root = document.getElementById('ops-page-banners');
                if (!root) {
                    root = document.createElement('div');
                    root.id = 'ops-page-banners';
                    document.body.prepend(root);
                }
                let banners = document.getElementById('ops-system-banners');
                if (!banners) {
                    banners = document.createElement('div');
                    banners.id = 'ops-system-banners';
                    banners.className = 'system-banners';
                    root.append(banners);
                }
                banners.append(banner);
            }
            const pluginLabel = plugins === 1 ? 'plugin' : 'plugins';
            const moduleLabel = count === 1 ? 'endpoint module' : 'endpoint modules';
            banner.querySelector('[data-market-update-count]').textContent =
                `Updates are available for ${plugins} ${pluginLabel} and ${count} ${moduleLabel}.`;
        }
        syncSystemBannerOffset();
    } catch {
    }
}

if (marketUpdateTemplate) {
    window.addEventListener('pageshow', refreshMarketplaceUpdates);
}
