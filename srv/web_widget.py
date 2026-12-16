import ipaddress
import json
import logging
import os
import re
import shutil
import threading
import time
from html import escape
from urllib.parse import urlsplit
from uuid import uuid4

from active_broadcast_store import RUNTIME_DIR, broadcast_widget_visibility
from broadcasts import public_message_values
from srv import developer_short_message
from srv.web.branding import ACCENT_COLORS, accent_color_key


MODULE = "webwidget"
NAME = "Web Widget"
DESCRIPTION = "Display alerts on a website using an embeddable widget"
DEFAULT_ACCENT = "#C8654C"
MAX_EXPIRED_HOURS = 720
MAX_CUSTOM_CSS_BYTES = 8_000
LIVE_ALERT_SECONDS = 5 * 60
WIDGET_ICONS = {"warning": "fa-triangle-exclamation", "bell": "fa-bell"}
LOGGER = logging.getLogger(__name__)
ORIGIN_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
RECORDING_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
RECORDINGS_FOLDER = "web-widget-recordings"
ENDPOINTS = "web_widget_endpoints"
ALERTS = "web_widget_alerts"
DEFAULTS = {
    "name": "",
    "title": "Alerts",
    "origins": [],
    "theme": "system",
    "position": "right",
    "accent": DEFAULT_ACCENT,
    "custom_css": "",
    "widget_icon": "warning",
    "expired_hours": 0,
    "banner_seconds": 12,
    "fullscreen_emergencies": True,
    "show_images": True,
    "include_audio": False,
}
_schema_lock = threading.Lock()
_schema_ready = False


def normalize_origin(value):
    if not value or len(value) > 300 or not value.isascii() or re.search(r"[\s\\%]", value):
        raise ValueError("Enter full website origins such as https://example.org.")
    try:
        parts = urlsplit(value)
        hostname = parts.hostname or ""
        port = parts.port
        if (
            parts.scheme not in {"http", "https"} or parts.path not in {"", "/"}
            or parts.query or parts.fragment or parts.username is not None
            or parts.password is not None or port == 0 or not hostname
            or parts.netloc.endswith(":")
        ):
            raise ValueError
        if ":" in hostname:
            hostname = f"[{ipaddress.IPv6Address(hostname).compressed}]"
        elif len(hostname) > 253 or not all(ORIGIN_HOST.fullmatch(label) for label in hostname.split(".")):
            raise ValueError
    except ValueError:
        raise ValueError("Enter full website origins such as https://example.org.") from None
    if port and port != (443 if parts.scheme == "https" else 80):
        hostname += f":{port}"
    return f"{parts.scheme}://{hostname}"


def clean_values(values):
    values = dict(values)
    for field, limit in (("name", 120), ("title", 60)):
        values[field] = str(values[field]).strip()
        if not 1 <= len(values[field]) <= limit:
            raise ValueError(f"Enter a {field} with at most {limit} characters.")
    origin_text = values["origins"]
    origins = dict.fromkeys(normalize_origin(item) for item in re.split(r"[\s,]+", origin_text.strip()) if item)
    if len(origins) > 50:
        raise ValueError("Enter up to 50 allowed website origins.")
    values["origins"] = list(origins)
    if values["theme"] not in {"system", "light", "dark"} or values["position"] not in {"left", "right"}:
        raise ValueError("Select a valid theme and position.")
    if values["widget_icon"] not in WIDGET_ICONS:
        raise ValueError("Select a valid Alerts button icon.")
    if not HEX_COLOR.fullmatch(values["accent"]):
        raise ValueError("Select a valid accent color.")
    if len(values["custom_css"].encode("utf-8")) > MAX_CUSTOM_CSS_BYTES:
        raise ValueError(f"Custom CSS must be {MAX_CUSTOM_CSS_BYTES:,} bytes or less.")
    for field, minimum, maximum, label in (
        ("expired_hours", 0, MAX_EXPIRED_HOURS, "Expired broadcast retention"),
        ("banner_seconds", 0, 60, "Banner duration"),
    ):
        try:
            number = int(values[field])
        except (ValueError, TypeError):
            number = minimum - 1
        if not minimum <= number <= maximum:
            raise ValueError(f"{label} must be between {minimum} and {maximum}.")
        values[field] = number
    return values


def ensure_schema(connect):
    global _schema_ready
    with _schema_lock:
        if _schema_ready:
            return
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {ENDPOINTS} ("
                    "id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                    "token CHAR(32) NOT NULL UNIQUE, name VARCHAR(120) NOT NULL, config TEXT NOT NULL"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                )
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {ALERTS} ("
                    "id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                    "endpoint_id BIGINT UNSIGNED NOT NULL, event_id VARCHAR(128) NOT NULL, "
                    "created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), "
                    "payload MEDIUMTEXT NOT NULL, UNIQUE KEY (endpoint_id, event_id), "
                    "KEY (endpoint_id, created_at), KEY (event_id), KEY (created_at), "
                    f"FOREIGN KEY (endpoint_id) REFERENCES {ENDPOINTS}(id) ON DELETE CASCADE"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                )
            conn.commit()
            _schema_ready = True
        finally:
            conn.close()


def config(row):
    saved = json.loads(row["config"])
    return {**DEFAULTS, **saved, "name": row["name"]}


def _form_values(form):
    return {
        key: key in form if isinstance(default, bool) else form.get(key, default)
        for key, default in DEFAULTS.items()
    }


def _embed_html(snippet):
    return f"""<div class="row"><label for="widget-embed">Embed code</label>
<textarea id="widget-embed" class="control" rows="3" readonly spellcheck="false">{escape(snippet)}</textarea>
<button type="button" class="widget-copy" id="widget-copy">Copy embed code</button>
<span class="hint" id="widget-copy-status" aria-live="polite"></span>
<span class="hint">Paste this script into each webpage that should display these alerts.</span></div>
<script>
document.getElementById("widget-copy").addEventListener("click", async () => {{
    const code = document.getElementById("widget-embed");
    code.select();
    try {{
        await navigator.clipboard.writeText(code.value);
        document.getElementById("widget-copy-status").textContent = "Embed code copied.";
    }} catch {{
        document.getElementById("widget-copy-status").textContent = "Embed code selected. Use your browser's copy command.";
    }}
}});
</script>"""


def _form_html(values, error, submit, snippet=""):
    def h(value):
        return escape(str(value), quote=True)

    def options(key, choices):
        return "".join(
            f'<option value="{value}"{" selected" if values[key] == value else ""}>{label}</option>'
            for value, label in choices
        )

    def checkbox(key, label):
        checked = " checked" if values[key] else ""
        return (
            f'<label class="switch-row"><input type="checkbox" name="{key}" '
            f'style="width:auto;accent-color:var(--ops-accent)"{checked}>{label}</label>'
        )

    origins = values["origins"]
    if isinstance(origins, list):
        origins = "\n".join(origins)
    error_html = f'<div class="error" role="alert">{h(error)}</div>' if error else ""
    embed_html = _embed_html(snippet) if snippet else ""
    return f"""{error_html}<form method="post" class="grid form-surface">
<style>
.widget-options{{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(145px,1fr))}}
.widget-color{{width:56px;height:42px;padding:4px}}
.widget-css{{font-family:monospace}}
</style>
<div class="row"><label for="widget-name">Endpoint name</label>
<input id="widget-name" class="control" name="name" value="{h(values['name'])}" maxlength="120" required></div>
<div class="row"><label for="widget-title">Alerts label</label>
<input id="widget-title" class="control" name="title" value="{h(values['title'])}" maxlength="60" required></div>
<div class="widget-options">
<div class="row"><label for="widget-theme">Theme</label><select id="widget-theme" name="theme">
{options('theme', (('system', 'System'), ('light', 'Light'), ('dark', 'Dark')))}</select></div>
<div class="row"><label for="widget-position">Position</label><select id="widget-position" name="position">
{options('position', (('left', 'Bottom left'), ('right', 'Bottom right')))}</select></div>
<div class="row"><label for="widget-icon">Alerts button icon</label><select id="widget-icon" name="widget_icon">
{options('widget_icon', (('warning', 'Warning'), ('bell', 'Bell')))}</select></div>
<div class="row"><label for="widget-accent">Accent color</label>
<input id="widget-accent" class="control widget-color" type="color" name="accent" value="{h(values['accent'])}"></div>
</div>
<div class="widget-options">
<div class="row"><label for="widget-history">Keep expired broadcasts shown for (hours)</label>
<input id="widget-history" class="control" type="number" name="expired_hours" min="0" max="{MAX_EXPIRED_HOURS}" value="{h(values['expired_hours'])}" required></div>
<div class="row"><label for="widget-banner">Banner duration (seconds)</label>
<input id="widget-banner" class="control" type="number" name="banner_seconds" min="0" max="60" value="{h(values['banner_seconds'])}" required></div>
</div>
<div class="row"><label for="widget-origins">Allowed website origins</label>
<textarea id="widget-origins" class="control" rows="3" name="origins" maxlength="15000"
placeholder="https://example.org">{h(origins)}</textarea></div>
{checkbox('fullscreen_emergencies', 'Full-screen emergency popups')}
{checkbox('show_images', 'Show alert images')}
{checkbox('include_audio', 'Allow visitors to play alert audio')}
<div class="row"><label for="widget-custom-css">Custom CSS</label>
<textarea id="widget-custom-css" class="control widget-css" rows="8" name="custom_css"
maxlength="{MAX_CUSTOM_CSS_BYTES}" spellcheck="false" aria-describedby="widget-css-help">
{h(values['custom_css'])}</textarea>
<span class="hint" id="widget-css-help">CSS for the embedded widget. <code>.toggle</code> styles Alerts button.</span></div>
{embed_html}
<button class="widget-submit" type="submit">{h(submit)}</button></form>"""


class WebWidgetEditor:
    def __init__(self, connect, query, execute, frame):
        self.connect = connect
        self.query = query
        self.execute = execute
        self.frame = frame

    def forms(self):
        return {"widget": {"label": NAME, "description": DESCRIPTION}}

    def render_form(self, form_type, request, conn_factory, page, user):
        if form_type not in self.forms():
            return page(NAME, "<p>Endpoint form not found.</p>", "endpoints", user, status=404)
        return self.edit(request, page, user)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        match = re.fullmatch(r"widget-([0-9]{1,20})", str(endpoint_id or ""))
        if action not in {"edit", "delete"} or not match:
            return page(NAME, "<p>Invalid endpoint action.</p>", "endpoints", user, status=400)
        ensure_schema(self.connect)
        rows = self.query(f"SELECT * FROM {ENDPOINTS} WHERE id=%s", (match[1],))
        if not rows:
            return page(NAME, "<p>Endpoint not found.</p>", "endpoints", user, status=404)
        row = rows[0]
        if action == "edit":
            return self.edit(request, page, user, row)
        if request.method == "POST":
            self.execute(f"DELETE FROM {ENDPOINTS} WHERE id=%s", (row["id"],))
            return self.saved(page, user)
        body = (
            '<form method="post" class="grid surface">'
            f'<p class="meta">Delete {escape(row["name"])} and its alert history?</p>'
            '<button class="danger" type="submit">Delete Endpoint</button></form>'
        )
        return self.render_editor(page, body, user)

    def edit(self, request, page, user, row=None):
        ensure_schema(self.connect)
        accent, _, _ = self.editor_colors(user)
        values = config(row) if row else {**DEFAULTS, "accent": accent}
        error = ""
        token = row["token"] if row else ""
        if request.method == "POST":
            values = _form_values(request.form)
            try:
                cleaned = clean_values(values)
            except ValueError as exc:
                error = str(exc)
            else:
                name = cleaned.pop("name")
                payload = json.dumps(cleaned)
                if row:
                    self.execute(f"UPDATE {ENDPOINTS} SET name=%s, config=%s WHERE id=%s", (name, payload, row["id"]))
                    return self.saved(page, user)
                token = uuid4().hex
                self.execute(f"INSERT INTO {ENDPOINTS} (token, name, config) VALUES (%s,%s,%s)", (token, name, payload))
                return self.render_editor(page, self.embed_confirmation(request, token), user)
        snippet = self.snippet(request, token) if token else ""
        body = _form_html(values, error, "Save Web Widget" if row else "Add Web Widget", snippet)
        return self.render_editor(page, body, user)

    @staticmethod
    def snippet(request, token):
        script_url = request.url_root.rstrip("/") + "/api/web-widget-assets/web-widget.js"
        return f'<script src="{escape(script_url, quote=True)}" data-ops-widget="{token}" defer></script>'

    @staticmethod
    def editor_colors(user):
        return ACCENT_COLORS[accent_color_key((user or {}).get("accent_color"))]

    def render_editor(self, page, body, user):
        accent, _, foreground = self.editor_colors(user)
        style = (
            f"<style>:root{{--ops-accent:{accent};--ops-on-accent:{foreground}}}"
            ".widget-submit,.widget-copy,.widget-submit:hover,.widget-copy:hover"
            "{background:var(--ops-accent);color:var(--ops-on-accent)}</style>"
        )
        return page(NAME, self.frame(style + body), "endpoints", user)

    def embed_confirmation(self, request, token):
        return f"""<div class="grid surface">
<p class="success" role="status">Web Widget added.</p>
{_embed_html(self.snippet(request, token))}
<a class="button widget-submit" href="/admin/manage-endpoints" target="_top">Return to Manage Endpoints</a></div>"""

    @staticmethod
    def saved(page, user):
        body = (
            "<script>window.top.location.href='/admin/manage-endpoints'</script>"
            '<p>Endpoint saved. <a target="_top" href="/admin/manage-endpoints">Return to Manage Endpoints</a>.</p>'
        )
        return page(NAME, body, "endpoints", user)


class WebWidgetOutput:
    def __init__(self, connect, dict_connect, fetch_broadcast, ready, failed):
        self.connect = connect
        self.dict_connect = dict_connect
        self.fetch_broadcast = fetch_broadcast
        self.ready = ready
        self.failed = failed
        self.next_prune = 0
        self.prune_lock = threading.Lock()

    def count(self):
        ensure_schema(self.connect)
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {ENDPOINTS}")
                return cur.fetchone()[0]
        finally:
            conn.close()

    def get_endpoint_status(self):
        ensure_schema(self.connect)
        conn = self.dict_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT id, name FROM {ENDPOINTS} ORDER BY name, id")
                rows = cur.fetchall()
        finally:
            conn.close()
        return {
            "module": MODULE, "display_name": NAME, "name": NAME, "description": DESCRIPTION,
            "input_type": "Output", "system_builtin": True, "enabled": True, "loaded": True,
            "trusted": True, "can_load": True, "input_capable": False, "output_capable": True,
            "endpoints": [
                {
                    "id": f"widget-{row['id']}", "name": row["name"], "type": NAME, "status": "Configured",
                    "direction": "Output", "input_type": "Output", "output_capable": True,
                    "available": True, "capabilities": ["output"],
                }
                for row in rows
            ],
        }

    def archive_audio(self, event_id, recording, runtime_dir):
        if not RECORDING_ID.fullmatch(str(event_id)) or recording.stat().st_size <= 44:
            return
        conn = self.dict_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT ep.name, ep.config FROM {ENDPOINTS} ep "
                    f"JOIN {ALERTS} a ON a.endpoint_id=ep.id WHERE a.event_id=%s",
                    (event_id,),
                )
                enabled = any(config(row)["include_audio"] for row in cur.fetchall())
        finally:
            conn.close()
        if not enabled:
            return
        root = runtime_dir / RECORDINGS_FOLDER
        root.mkdir(parents=True, exist_ok=True)
        target = root / f"{event_id}.wav"
        if not target.exists():
            try:
                os.link(recording, target)
            except FileExistsError:
                pass
            except OSError:
                temporary = root / f"{uuid4().hex}.tmp"
                try:
                    shutil.copyfile(recording, temporary)
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)

    def prune_history(self):
        with self.prune_lock:
            if time.monotonic() < self.next_prune:
                return
            self.next_prune = time.monotonic() + 3600
        max_age = MAX_EXPIRED_HOURS * 3600
        visible = broadcast_widget_visibility(max_age)
        cutoff = time.time() - max_age
        conn = self.dict_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT DISTINCT event_id FROM {ALERTS} WHERE created_at < FROM_UNIXTIME(%s)",
                    (cutoff,),
                )
                removable = [row["event_id"] for row in cur.fetchall() if row["event_id"] not in visible]
                for start in range(0, len(removable), 500):
                    batch = removable[start:start + 500]
                    placeholders = ",".join(["%s"] * len(batch))
                    cur.execute(
                        f"DELETE FROM {ALERTS} WHERE created_at < FROM_UNIXTIME(%s) AND event_id IN ({placeholders})",
                        (cutoff, *batch),
                    )
            conn.commit()
        finally:
            conn.close()
        for path in (RUNTIME_DIR / RECORDINGS_FOLDER).glob("*.wav"):
            try:
                if path.stem not in visible and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None):
        if action not in {"sendmsg", "prepare_audio", "prepare_livepage"}:
            return
        match_all = any(str(value).lower() in {"all", "0"} for value in sub_targets)
        ids = [value[7:] for value in sub_targets if re.fullmatch(r"widget-[0-9]{1,20}", value)]
        if not (match_all or ids):
            self.failed(MODULE, stream_id)
            return
        metadata = metadata or {}
        live = action == "prepare_livepage"
        record = {} if live else (metadata if metadata.get("broadcast_id") else self.fetch_broadcast(msg_id) or metadata)
        event_id = str(stream_id if live else record.get("broadcast_id") or record.get("id") or stream_id)
        kind = "Line-in" if metadata.get("runtime_kind") in {"linein", "multicast_linein"} else "Page"
        public = public_message_values(record.get("public_message")) or {}
        overrides = {field: value for field, value in public.items() if value.strip()}
        if "shortmessage" in overrides:
            overrides["shortmessage"] = developer_short_message(overrides["shortmessage"])
        if public:
            overrides["name"] = ""
        record = {**record, **overrides}
        payload = {
            field: str(record.get(field) or "")[:limit]
            for field, limit in (
                ("name", 250), ("shortmessage", 4000), ("longmessage", 20000),
                ("icon", 1024), ("image", 4096), ("audio", 40000), ("type", 64),
                ("sender", 250), ("priority", 64), ("source_module", 100), ("font", 250), ("color", 7),
            )
        }
        payload["type"] = payload["type"] or (kind if live else "Message")
        payload["live"] = live
        payload["public_audio"] = bool(overrides.get("audio"))
        payload["recorded"] = action == "prepare_audio" and not payload["public_audio"]
        ensure_schema(self.connect)
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                where = "" if match_all else "WHERE id IN (" + ",".join(["%s"] * len(ids)) + ")"
                cur.execute(
                    f"INSERT INTO {ALERTS} (endpoint_id, event_id, payload) "
                    f"SELECT id, %s, %s FROM {ENDPOINTS} {where} "
                    "ON DUPLICATE KEY UPDATE payload=VALUES(payload)",
                    (event_id, json.dumps(payload), *([] if match_all else ids)),
                )
            conn.commit()
        finally:
            conn.close()
        if action != "sendmsg":
            self.ready(MODULE, stream_id)
        try:
            self.prune_history()
        except Exception:
            LOGGER.exception("Could not prune Web Widget history")

