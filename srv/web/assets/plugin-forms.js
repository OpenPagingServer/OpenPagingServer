let coastlines;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const radians = Math.PI / 180;

function landPath() {
    coastlines ??= fetch("/assets/plugin-map-osm.json").then(response => {
        if (!response.ok) throw new Error("Map data unavailable");
        return response.json();
    }).then(rings => {
        const path = new Path2D();
        for (const ring of rings) {
            path.moveTo(...ring[0]);
            for (const point of ring.slice(1)) path.lineTo(...point);
            path.closePath();
        }
        return path;
    });
    return coastlines;
}

function project(latitude, longitude) {
    const angle = clamp(latitude, -85.05112878, 85.05112878) * radians;
    return [(longitude + 180) / 360, (1 - Math.asinh(Math.tan(angle)) / Math.PI) / 2];
}

function locationPicker(root) {
    const canvas = root.querySelector("canvas");
    const context = canvas.getContext("2d");
    if (!context) return;
    const latitude = root.querySelector("[data-latitude]");
    const longitude = root.querySelector("[data-longitude]");
    const status = root.querySelector("[data-map-status]");
    let centerX = 0.5;
    let centerY = 0.42;
    let zoom = 1;
    let width = 0;
    let height = 0;
    let mark;
    let land;
    let drag;
    let frame = 0;
    const scale = () => Math.min(width, height * 1.7) * zoom;

    function draw() {
        frame = 0;
        const ratio = Math.min(window.devicePixelRatio || 1, 2);
        width = canvas.clientWidth;
        height = canvas.clientHeight;
        const pixelWidth = Math.round(width * ratio);
        const pixelHeight = Math.round(height * ratio);
        if (!pixelWidth || !pixelHeight) return;
        if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
            canvas.width = pixelWidth;
            canvas.height = pixelHeight;
        }
        const size = scale();
        context.setTransform(ratio, 0, 0, ratio, 0, 0);
        const colors = getComputedStyle(root);
        context.fillStyle = colors.getPropertyValue("--plugin-map-water").trim();
        context.fillRect(0, 0, width, height);
        context.translate(width / 2 - centerX * size, height / 2 - centerY * size);
        context.scale(size, size);
        if (land) {
            context.fillStyle = colors.getPropertyValue("--plugin-map-land").trim();
            context.fill(land, "evenodd");
        }
        context.strokeStyle = colors.getPropertyValue("--plugin-map-grid").trim();
        context.lineWidth = 1 / size;
        context.beginPath();
        for (let step = 0; step <= 12; step++) {
            context.moveTo(step / 12, 0);
            context.lineTo(step / 12, 1);
        }
        for (let degrees = -60; degrees <= 60; degrees += 30) {
            const [, y] = project(degrees, 0);
            context.moveTo(0, y);
            context.lineTo(1, y);
        }
        context.stroke();
        if (mark) {
            context.fillStyle = colors.getPropertyValue("--plugin-primary").trim();
            context.strokeStyle = "#fff";
            context.lineWidth = 2 / size;
            context.beginPath();
            context.arc(mark[0], mark[1], 6 / size, 0, Math.PI * 2);
            context.fill();
            context.stroke();
        }
    }

    function redraw() {
        if (!frame) frame = requestAnimationFrame(draw);
    }

    function move(x, y) {
        centerX = clamp(x, 0, 1);
        centerY = clamp(y, 0, 1);
        redraw();
    }

    function worldPoint(x, y) {
        return [centerX + (x - width / 2) / scale(), centerY + (y - height / 2) / scale()];
    }

    function select(x, y) {
        if (x < 0 || x > 1 || y < 0 || y > 1) return;
        latitude.value = (Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) / radians).toFixed(6);
        longitude.value = (x * 360 - 180).toFixed(6);
        mark = [x, y];
        redraw();
    }

    function coordinatesChanged(center = false) {
        const lat = latitude.valueAsNumber;
        const lon = longitude.valueAsNumber;
        mark = Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) < 90 && Math.abs(lon) <= 180
            ? project(lat, lon) : undefined;
        if (mark && center) {
            zoom = 3;
            move(...mark);
        }
        redraw();
    }

    function changeZoom(factor) {
        zoom = clamp(zoom * factor, 1, 18);
        redraw();
    }

    const mapPosition = event => {
        const bounds = canvas.getBoundingClientRect();
        return [event.clientX - bounds.left, event.clientY - bounds.top];
    };

    canvas.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        drag = {id: event.pointerId, x: event.clientX, y: event.clientY, centerX, centerY, moved: false};
        canvas.setPointerCapture(event.pointerId);
    });
    canvas.addEventListener("pointermove", event => {
        if (drag?.id !== event.pointerId) return;
        const dx = event.clientX - drag.x;
        const dy = event.clientY - drag.y;
        if (!drag.moved && Math.hypot(dx, dy) < 5) return;
        drag.moved = true;
        move(drag.centerX - dx / scale(), drag.centerY - dy / scale());
    });
    canvas.addEventListener("pointerup", event => {
        if (drag?.id !== event.pointerId) return;
        if (!drag.moved) select(...worldPoint(...mapPosition(event)));
        drag = undefined;
    });
    canvas.addEventListener("lostpointercapture", () => { drag = undefined; });
    canvas.addEventListener("keydown", event => {
        const step = 35 / scale();
        switch (event.key) {
            case "ArrowLeft": move(centerX - step, centerY); break;
            case "ArrowRight": move(centerX + step, centerY); break;
            case "ArrowUp": move(centerX, centerY - step); break;
            case "ArrowDown": move(centerX, centerY + step); break;
            case "+": changeZoom(1.5); break;
            case "-": changeZoom(1 / 1.5); break;
            case "Enter": select(centerX, centerY); break;
            default: return;
        }
        event.preventDefault();
    });
    root.querySelector('[data-map-zoom="in"]').addEventListener("click", () => changeZoom(1.5));
    root.querySelector('[data-map-zoom="out"]').addEventListener("click", () => changeZoom(1 / 1.5));
    latitude.addEventListener("input", () => coordinatesChanged(true));
    longitude.addEventListener("input", () => coordinatesChanged(true));
    new ResizeObserver(redraw).observe(canvas);
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change", redraw);
    coordinatesChanged(true);
    landPath().then(path => {
        land = path;
        redraw();
    }).catch(() => {
        status.textContent = "Map data is unavailable. You can enter coordinates above.";
    });
}

function selectionPicker(root) {
    const dropdown = root.querySelector("details");
    const summary = root.querySelector("[data-plugin-selection]");
    function update() {
        const items = [...root.querySelectorAll("input[type=checkbox]:checked")];
        summary.textContent = items.length ? items.map(item => item.labels[0].textContent.trim()).join(", ") : root.dataset.emptyLabel;
    }
    dropdown.addEventListener("change", update);
    dropdown.addEventListener("keydown", event => {
        if (event.key === "Escape" && dropdown.open) {
            dropdown.open = false;
            dropdown.querySelector("summary").focus();
        }
    });
    update();
}

document.querySelectorAll("[data-plugin-location]").forEach(locationPicker);
document.querySelectorAll("[data-plugin-multiselect]").forEach(selectionPicker);

document.querySelectorAll("[data-plugin-toolbar-menu]").forEach(menu => {
    document.addEventListener("click", event => {
        if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
    menu.addEventListener("keydown", event => {
        if (event.key !== "Escape" || !menu.open) return;
        menu.open = false;
        menu.querySelector("summary").focus();
    });
});

document.querySelectorAll("[data-plugin-page-picker]").forEach(picker => {
    picker.addEventListener("change", () => window.location.assign(picker.value));
});
