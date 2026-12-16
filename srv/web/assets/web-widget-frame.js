(() => {
    const settings = document.body.dataset;
    const widget = document.querySelector(".widget");
    const panel = document.getElementById("panel");
    const banner = document.getElementById("banner");
    const bannerContent = document.getElementById("banner-content");
    const toggle = document.getElementById("toggle");
    const history = document.getElementById("alerts");
    const emergency = document.getElementById("emergency");
    const emergencyContent = document.getElementById("emergency-content");
    const emergencyDismiss = document.getElementById("emergency-dismiss");
    const fullscreenEmergencies = settings.fullscreenEmergencies !== "false";
    emergency.classList.toggle("compact", !fullscreenEmergencies);
    let emergencyQueue = [];
    let currentEmergency = "";
    const shownEmergencies = new Set();
    const count = document.getElementById("count");
    const seen = new Set();
    const messageFonts = new Map();
    const audioLoaders = new WeakMap();
    const audioVisibility = new IntersectionObserver((entries) => {
        for (const {isIntersecting, target} of entries) {
            if (!isIntersecting) continue;
            audioVisibility.unobserve(target);
            audioLoaders.get(target)?.();
        }
    });
    let initialized = false;
    let pollingStarted = false;
    const unread = new Set();
    let bannerTimer;
    let bannerId = "";
    let lastResult = "";
    let pendingResult = null;
    let viewportWidth = 460;
    let viewportHeight = 740;

    function resize() {
        const compact = banner.hidden && panel.hidden;
        const expandedWidth = Math.min(viewportWidth, 420);
        const cornerEmergency = emergency.open && !fullscreenEmergencies;
        const empty = compact && toggle.hidden && !emergency.open;
        widget.toggleAttribute("data-expanded", !compact);
        document.body.style.setProperty("--layout-width", expandedWidth + "px");
        document.body.style.setProperty("--layout-height", viewportHeight + "px");
        const bounds = widget.getBoundingClientRect();
        const width = cornerEmergency ? expandedWidth : bounds.width;
        const height = cornerEmergency ? emergency.getBoundingClientRect().height + 32 : bounds.height;
        window.parent.postMessage({
            type: "ops-widget-size",
            width: empty ? 0 : Math.ceil(width),
            height: empty ? 0 : Math.min(viewportHeight, Math.ceil(height)),
            modal: emergency.open && fullscreenEmergencies,
            position: settings.position,
            title: document.title,
        }, settings.site);
    }

    window.addEventListener("message", (event) => {
        if (event.origin !== settings.site || event.source !== window.parent) return;
        const {type, width, height, shownEmergencies: shown} = event.data || {};
        if (type !== "ops-widget-viewport" || !Number.isFinite(width) || !Number.isFinite(height)) return;
        viewportWidth = Math.min(460, Math.max(0, width));
        viewportHeight = Math.min(740, Math.max(0, height));
        if (Array.isArray(shown)) shown.forEach((id) => shownEmergencies.add(id));
        resize();
        if (!pollingStarted) {
            pollingStarted = true;
            refresh();
        }
    });
    const sizeObserver = new ResizeObserver(resize);
    sizeObserver.observe(widget);
    sizeObserver.observe(emergency);
    resize();

    const element = (tag, className, content) => {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (content) node.textContent = content;
        return node;
    };

    function alertIcon(alert) {
        const holder = element("span", "alert-icon");
        holder.setAttribute("aria-hidden", "true");
        const icon = element("i", alert.icon_class || "fa-solid " + alert.fallback_icon);
        holder.append(icon);
        if (alert.icon) {
            const image = element("img");
            image.alt = "";
            image.hidden = true;
            image.addEventListener("load", () => {
                image.hidden = false;
                icon.hidden = true;
            });
            image.src = alert.icon;
            holder.append(image);
        }
        return holder;
    }

    function stopObservingAudio(container) {
        for (const holder of container.querySelectorAll(".alert-audio")) audioVisibility.unobserve(holder);
    }

    function audioControl(url, urgent) {
        const holder = element("div", "alert-audio");
        const status = element("span", "muted", "Loading audio…");
        status.setAttribute("role", "status");
        holder.append(status);
        let retryDelay = 3000;

        function showRetry() {
            if (!holder.isConnected) return;
            status.textContent = "Audio unavailable.";
            const retry = element("button", "play", "Retry audio");
            retry.type = "button";
            retry.addEventListener("click", () => {
                retryDelay = 3000;
                status.textContent = "Loading audio…";
                holder.replaceChildren(status);
                load();
            }, {once: true});
            holder.replaceChildren(status, retry);
        }

        async function load() {
            if (!holder.isConnected) return;
            if (!holder.getClientRects().length) {
                audioVisibility.observe(holder);
                return;
            }
            try {
                const response = await fetch(url, {method: "HEAD", credentials: "omit", cache: "no-store"});
                if (!holder.isConnected) return;
                if (response.status === 202) {
                    status.textContent = "Audio is pending";
                    setTimeout(load, retryDelay);
                    retryDelay = Math.min(retryDelay * 1.5, 15000);
                    return;
                }
                if (!response.ok || !response.headers.get("Content-Type")?.startsWith("audio/")) {
                    showRetry();
                    return;
                }
                const audio = element("audio");
                audio.controls = true;
                audio.preload = "auto";
                audio.addEventListener("error", showRetry, {once: true});
                audio.addEventListener("pause", applyPending);
                audio.addEventListener("ended", applyPending);
                holder.replaceChildren(audio);
                audio.src = url;
            } catch {
                showRetry();
            }
        }

        audioLoaders.set(holder, load);
        if (urgent) queueMicrotask(load);
        else audioVisibility.observe(holder);
        return holder;
    }

    function applyMessageFont(node, font) {
        if (!font) return;
        if (font.family) {
            const family = font.generic ? font.family : JSON.stringify(font.family);
            node.style.fontFamily = family + ", Roboto, sans-serif";
            return;
        }
        if (!messageFonts.has(font.id)) {
            const family = "ops-alert-" + font.id;
            document.fonts.add(new FontFace(family, "url(" + JSON.stringify(font.url) + ")"));
            messageFonts.set(font.id, family);
        }
        node.style.fontFamily = messageFonts.get(font.id) + ", Roboto, sans-serif";
    }

    function applyPending() {
        if (!pendingResult) return;
        const audio = Array.from(history.querySelectorAll("audio"));
        if (pendingResult.length && audio.some((player) => !player.paused)) return;
        const alerts = pendingResult;
        pendingResult = null;
        if (!alerts.length) audio.forEach((player) => player.pause());
        updateHistory(alerts);
    }

    function alertCard(alert, urgent = false) {
        const item = element(urgent ? "article" : "li", "alert");
        const color = /^#?([0-9a-f]{6})$/i.exec(alert.color || "");
        if (color) item.style.borderInlineStart = "4px solid #" + color[1];
        const header = element("div", "alert-header");
        const text = element("div", "alert-heading");
        const title = element("h2", "", alert.title);
        applyMessageFont(title, alert.font);
        if (urgent) title.id = "emergency-title";
        text.append(title);
        const time = element("time");
        const date = new Date(alert.received * 1000);
        time.dateTime = date.toISOString();
        time.textContent = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "short"}).format(date);
        const details = element("div", "muted");
        if (alert.sender) details.append(document.createTextNode(alert.sender + " · "));
        details.append(time);
        if (!urgent && alert.priority && !/^normal$/i.test(alert.priority)) {
            details.append(document.createTextNode(" · " + alert.priority));
        }
        if (!alert.active) details.append(document.createTextNode(" · Expired"));
        text.append(details);
        header.append(alertIcon(alert), text);
        item.append(header);
        if (alert.message_html) {
            const message = element("div", "message");
            applyMessageFont(message, alert.font);
            message.innerHTML = alert.message_html;
            for (const link of message.querySelectorAll("a[href]")) {
                if (!link.getAttribute("href") || !["http:", "https:", "mailto:"].includes(link.protocol)) {
                    link.removeAttribute("href");
                    continue;
                }
                link.target = "_blank";
                link.rel = "noopener noreferrer";
            }
            item.append(message);
        }
        if (alert.image) {
            const image = element("img", "alert-image");
            image.alt = "Alert image";
            if (!urgent) image.loading = "lazy";
            image.addEventListener("error", () => image.remove(), {once: true});
            image.src = alert.image;
            item.append(image);
        }
        if (alert.audio) item.append(audioControl(alert.audio, urgent));
        return item;
    }

    function updateHistory(alerts) {
        stopObservingAudio(history);
        history.replaceChildren(...alerts.map((alert) => alertCard(alert)));
        toggle.hidden = alerts.length === 0;
        if (toggle.hidden) {
            setPanel(false);
            dismissBanner();
        }
        resize();
    }

    function dismissBanner() {
        clearTimeout(bannerTimer);
        banner.hidden = true;
        bannerId = "";
        resize();
    }

    function updateCount() {
        count.textContent = unread.size > 99 ? "99+" : String(unread.size);
        count.hidden = !unread.size;
    }

    function showBanner(alert) {
        const seconds = Number(settings.bannerSeconds);
        if (!seconds || !panel.hidden || emergency.open) return;
        const preview = element("button", "banner-preview");
        preview.type = "button";
        const title = element("strong", "banner-title", alert.title);
        applyMessageFont(title, alert.font);
        preview.append(alertIcon(alert), title);
        preview.addEventListener("click", () => setPanel(true));
        bannerContent.replaceChildren(preview);
        banner.hidden = false;
        bannerId = alert.id;
        clearTimeout(bannerTimer);
        bannerTimer = setTimeout(dismissBanner, seconds * 1000);
        resize();
    }

    function showNextEmergency() {
        if (emergency.open) return;
        while (emergencyQueue.length) {
            const alert = emergencyQueue.shift();
            if (shownEmergencies.has(alert.id)) continue;
            dismissBanner();
            history.querySelectorAll("audio").forEach((audio) => audio.pause());
            currentEmergency = alert.id;
            emergencyContent.replaceChildren(alertCard(alert, true));
            if (fullscreenEmergencies) emergency.showModal();
            else emergency.show();
            shownEmergencies.add(alert.id);
            window.parent.postMessage({type: "ops-widget-emergency-shown", id: alert.id}, settings.site);
            resize();
            return;
        }
    }

    emergencyDismiss.addEventListener("click", () => emergency.close());
    emergency.addEventListener("close", () => {
        currentEmergency = "";
        stopObservingAudio(emergencyContent);
        emergencyContent.replaceChildren();
        showNextEmergency();
        if (!emergency.open) {
            if (!panel.hidden) document.getElementById("close").focus();
            else if (!toggle.hidden) toggle.focus();
            resize();
        }
    });

    function setPanel(open) {
        panel.hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
        if (open) {
            unread.clear();
            updateCount();
            dismissBanner();
            document.getElementById("close").focus();
        } else {
            history.querySelectorAll("audio").forEach((audio) => audio.pause());
            if (!toggle.hidden) toggle.focus();
        }
        resize();
    }

    toggle.addEventListener("click", () => setPanel(panel.hidden));
    document.getElementById("close").addEventListener("click", () => setPanel(false));
    document.getElementById("dismiss").addEventListener("click", () => {
        dismissBanner();
        toggle.focus();
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (emergency.open) {
            if (!fullscreenEmergencies) emergency.close();
            return;
        }
        if (!panel.hidden) setPanel(false);
        else if (!banner.hidden) {
            dismissBanner();
            toggle.focus();
        }
    });

    async function refresh() {
        try {
            const response = await fetch(settings.feed, {credentials: "omit", cache: "no-store"});
            if (!response.ok) return;
            const {alerts} = await response.json();
            const active = alerts.filter((alert) => alert.active);
            const activeIds = new Set(active.map((alert) => alert.id));
            const latest = active.filter((alert) => !seen.has(alert.id));
            seen.clear();
            activeIds.forEach((id) => seen.add(id));
            for (const id of unread) {
                if (!activeIds.has(id)) unread.delete(id);
            }
            if (initialized && panel.hidden) latest.forEach((alert) => unread.add(alert.id));
            updateCount();
            if (bannerId && !activeIds.has(bannerId)) dismissBanner();

            emergencyQueue = emergencyQueue.filter((alert) => activeIds.has(alert.id));
            const urgent = latest.filter((alert) => (alert.priority || "").trim().toLowerCase() === "emergency");
            emergencyQueue.push(...urgent);
            const bannerAlert = latest.find((alert) => !urgent.includes(alert) &&
                (initialized || Date.now() - alert.received * 1000 < Number(settings.recentSeconds) * 1000));
            initialized = true;
            const result = JSON.stringify(alerts);
            if (result !== lastResult) {
                lastResult = result;
                pendingResult = alerts;
                applyPending();
            }
            if (emergency.open && !activeIds.has(currentEmergency)) {
                emergency.close();
            } else {
                showNextEmergency();
                if (bannerAlert) showBanner(bannerAlert);
            }
        } catch {
            return;
        } finally {
            setTimeout(refresh, 15000);
        }
    }

})();

