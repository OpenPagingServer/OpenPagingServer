(() => {
    const script = document.currentScript;
    const token = script?.dataset.opsWidget;
    if (!/^[a-f0-9]{32}$/.test(token || "") || !/^https?:$/.test(location.protocol)) return;

    const mount = () => {
        const url = new URL("/api/web-widget/" + token, script.src);
        url.searchParams.set("site", location.origin);
        const noticeKey = "ops-widget-emergencies:" + url.origin + "/" + token;
        const readNotices = () => {
            try {
                const saved = JSON.parse(localStorage.getItem(noticeKey) || "[]");
                return Array.isArray(saved) ? saved.filter((id) => /^\d{1,20}$/.test(id)) : [];
            } catch {
                return [];
            }
        };
        const host = document.createElement("div");
        host.style.cssText = "all:initial;position:fixed;inset:auto 0 0 auto;z-index:2147483647";
        const frame = document.createElement("iframe");
        frame.title = "Alerts";
        frame.tabIndex = -1;
        frame.src = url.href;
        frame.referrerPolicy = "origin";
        frame.style.cssText = "display:block;border:0;width:0;height:0;color-scheme:light";
        const shadow = host.attachShadow({mode: "closed"});
        shadow.append(frame);

        const resize = (event) => {
            if (event.origin !== url.origin || event.source !== frame.contentWindow) return;
            const {type, width, height, position, title, modal, id} = event.data || {};
            if (type === "ops-widget-emergency-shown" && typeof id === "string" && /^\d{1,20}$/.test(id)) {
                try {
                    const shown = readNotices().filter((item) => item !== id);
                    localStorage.setItem(noticeKey, JSON.stringify([...shown, id].slice(-1000)));
                } catch {
                    return;
                }
                return;
            }
            if (type !== "ops-widget-size" || !Number.isFinite(width) || !Number.isFinite(height)) return;
            host.style.top = modal === true ? "0" : "auto";
            host.style.left = modal === true || position === "left" ? "0" : "auto";
            host.style.right = modal === true || position !== "left" ? "0" : "auto";
            frame.style.width = modal === true ? "100%" : Math.min(460, Math.max(0, width)) + "px";
            frame.style.height = modal === true ? "100%" : Math.min(740, Math.max(0, height)) + "px";
            frame.tabIndex = modal === true || width > 0 ? 0 : -1;
            if (typeof title === "string") frame.title = title;
        };
        window.addEventListener("message", resize);
        const sendViewport = () => {
            frame.contentWindow?.postMessage({
                type: "ops-widget-viewport",
                width: document.documentElement.clientWidth,
                height: document.documentElement.clientHeight,
                shownEmergencies: readNotices(),
            }, url.origin);
        };
        window.addEventListener("resize", sendViewport);
        frame.addEventListener("load", sendViewport);
        document.body.append(host);
    };

    if (document.body) mount();
    else document.addEventListener("DOMContentLoaded", mount, {once: true});
})();

