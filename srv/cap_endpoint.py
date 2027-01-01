"""Built-in CAP endpoints and their admin editor."""

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from html import escape
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pathlib import Path

from srv import cap, cap_inbound


NAME = "Common Alerting Protocol (CAP)"
DESCRIPTION = "Send and receive broadcasts using Common Alerting Protocol"
TABLE = "cap_endpoints"
TARGET_ID = re.compile(r"cap-([1-9][0-9]{0,19})")
FIELDS = ("name", "url", "sender", "status")
_schema_lock = threading.Lock()
_schema_ready = False


def ensure_schema(execute):
    global _schema_ready
    with _schema_lock:
        if not _schema_ready:
            execute(
                f"CREATE TABLE IF NOT EXISTS {TABLE} ("
                "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, name VARCHAR(120) NOT NULL, "
                "url TEXT NOT NULL, sender VARCHAR(255) NOT NULL, status VARCHAR(10) NOT NULL, "
                "bearer_token TEXT NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )
            _schema_ready = True


def module_info():
    return {
        "module": cap.MODULE, "display_name": NAME, "name": NAME, "description": DESCRIPTION,
        "input_type": "Input+Output", "system_builtin": True, "enabled": True, "loaded": True,
        "trusted": True, "can_load": True, "input_capable": True, "output_capable": True,
    }


def validate_config(values, bearer_token):
    if not 1 <= len(values["name"]) <= 120:
        raise ValueError("Enter an endpoint name of up to 120 characters.")
    url = values["url"]
    try:
        parts = urlsplit(url)
        if (len(url) > 2048 or not url.isascii() or re.search(r"[\s\\\x00-\x1f\x7f]", url)
                or parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None
                or "#" in url or parts.port == 0):
            raise ValueError
    except ValueError:
        raise ValueError("Enter a full HTTP or HTTPS URL without credentials or a fragment.") from None
    if bearer_token and (parts.scheme != "https" or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", bearer_token)):
        raise ValueError("Bearer tokens require HTTPS and may not contain spaces or special characters.")
    if len(bearer_token) > 4096:
        raise ValueError("Enter a bearer token of up to 4096 characters.")
    if not cap.CAP_ID.fullmatch(values["sender"]):
        raise ValueError("Enter a CAP sender ID without whitespace or commas.")
    if values["status"] not in {"Actual", "Test"}:
        raise ValueError("Select Actual or Test status.")


class Editor:
    def __init__(self, query, execute, frame):
        self.query = query
        self.execute = execute
        self.frame = frame

    def forms(self):
        return {
            cap.MODULE: {"label": "CAP Output", "description": "Post broadcasts to a CAP receiver"},
            "push": {"label": "CAP Inbound Push", "description": "Receive CAP alerts on a dedicated URL"},
            "feed": {"label": "CAP Feed Subscription", "description": "Poll a CAP or Atom feed"},
            "ipaws": {"label": "IPAWS-OPEN Feed Subscription", "description": "Poll an authorized FEMA IPAWS-OPEN feed"},
        }

    def render_form(self, form_type, request, conn_factory, page, user):
        if form_type not in self.forms():
            return page(NAME, "<p>Endpoint form not found.</p>", "endpoints", user, status=404)
        if form_type != cap.MODULE:
            return self.edit_inbound(form_type, request, page, user)
        return self.edit(request, page, user)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        inbound = cap_inbound.INPUT_ID.fullmatch(endpoint_id or "")
        match = TARGET_ID.fullmatch(endpoint_id or "")
        if not (match or inbound) or action not in {"edit", "delete"}:
            return page(NAME, "<p>Invalid endpoint action.</p>", "endpoints", user, status=400)
        if inbound:
            cap_inbound.ensure_schema(self.execute)
            table, row_id = cap_inbound.TABLE, inbound[1]
        else:
            ensure_schema(self.execute)
            table, row_id = TABLE, match[1]
        rows = self.query(f"SELECT * FROM {table} WHERE id=%s", (row_id,))
        if not rows:
            return page(NAME, "<p>Endpoint not found.</p>", "endpoints", user, status=404)
        row = rows[0]
        if action == "edit":
            if inbound:
                return self.edit_inbound(row["mode"], request, page, user, row)
            return self.edit(request, page, user, row)
        if request.method == "POST":
            self.execute(f"DELETE FROM {table} WHERE id=%s", (row["id"],))
            return self.saved(page, user)
        body = (
            '<form method="post" class="grid surface">'
            f'<p>Delete {escape(row["name"])}?</p>'
            '<button class="danger" type="submit">Delete Endpoint</button></form>'
        )
        return page(NAME, self.frame(body), "endpoints", user)

    def edit_inbound(self, mode, request, page, user, row=None):
        cap_inbound.ensure_schema(self.execute)
        config = json.loads(row["config"]) if row else {}
        endpoint_fields = [("name", "Endpoint name", "text", 120), ("groups", "Recipient group IDs", "text", 256)]
        filter_fields = [
            ("senders", "Allowed CAP senders", "text", 2048),
            ("events", "Allowed CAP event codes", "text", 2048),
            ("geocodes", "Allowed CAP geocodes", "text", 2048),
            ("language", "CAP language filter (for example en-US)", "text", 32),
        ]
        feed_fields = []
        if mode != "push":
            feed_fields = [
                ("url", "Feed URL" if mode == "feed" else "IPAWS feed URL ending in /recent/{since}", "text", 2048),
                ("interval", "Poll interval in seconds (15 to 3600)", "number", 4),
                ("auth_header", "Authentication header name", "text", 80),
                ("auth_value", "Authentication header value", "password", 4096),
                ("cert", "Client certificate PEM path", "text", 1024),
                ("key", "Client private key PEM path (when separate)", "text", 1024),
            ]
            if mode == "ipaws":
                feed_fields.insert(2, ("lookback", "Maximum lookback in minutes (1 to 30)", "number", 2))
        audio_fields = [("audio_origins", "Allowed HTTPS audio origins", "text", 2048)]
        all_fields = endpoint_fields + feed_fields + filter_fields + audio_fields
        values = {**config, "name": row["name"] if row else "", "groups": row["group_ids"] if row else "",
                  "interval": config.get("interval", 60), "lookback": config.get("lookback", 5)}
        for key in ("senders", "events", "geocodes", "audio_origins"):
            values[key] = ", ".join(values.get(key, []))
        values["auth_value"] = ""
        enabled = bool(row["enabled"]) if row else mode == "push"
        audio = bool(config.get("allow_audio"))
        any_area = bool(config.get("any_area"))
        error = ""
        if request.method == "POST":
            values = {key: request.form.get(key, "").strip() for key, *_ in all_fields}
            values["severity"] = request.form.get("severity", "")
            enabled = "enabled" in request.form
            audio = "allow_audio" in request.form
            any_area = "any_area" in request.form
            try:
                for key, label, _, limit in all_fields:
                    if len(values[key]) > limit:
                        raise ValueError(f"{label} must be at most {limit} characters.")
                if not values["name"]:
                    raise ValueError("Enter an endpoint name.")
                groups = cap_inbound.configured_groups(self.query, values["groups"].replace(",", "."))
                saved = {
                    key: list(dict.fromkeys(re.split(r"[\s,]+", values[key]))) if values[key] else []
                    for key in ("senders", "events", "geocodes", "audio_origins")
                }
                saved["events"] = [item.upper() for item in saved["events"]]
                saved.update(severity=values["severity"], language=values["language"].lower(),
                             allow_audio=audio, any_area=any_area)
                if saved["severity"] and saved["severity"] not in cap_inbound.SEVERITIES:
                    raise ValueError("Select a supported CAP severity.")
                for allowed in saved["audio_origins"]:
                    parts = cap_inbound.usable_url(allowed)
                    if parts.scheme != "https" or parts.path not in {"", "/"} or parts.query:
                        raise ValueError("Enter HTTPS audio origins without paths or query parameters.")
                if mode != "push":
                    if not saved["geocodes"] and not any_area and enabled:
                        raise ValueError("Set a geocode filter or explicitly allow all areas.")
                    url = values["url"]
                    if mode == "ipaws" and not url.partition("?")[0].endswith("/recent/{since}"):
                        raise ValueError("The IPAWS feed URL must end in /recent/{since} before query parameters.")
                    parts = cap_inbound.usable_url(url)
                    header = values["auth_header"]
                    secret = values["auth_value"]
                    if not secret:
                        if "clear_auth" in request.form:
                            header = ""
                        elif header == config.get("auth_header"):
                            secret = config.get("auth_value", "")
                    if bool(header) != bool(secret) or (header and not re.fullmatch(r"[A-Za-z0-9-]+", header)):
                        raise ValueError("Enter a valid authentication header name and value.")
                    if header.lower() in {"host", "connection", "content-length", "transfer-encoding", "proxy-authorization"}:
                        raise ValueError("Select an end-to-end authentication header.")
                    if secret and not re.fullmatch(r"[ -~]+", secret):
                        raise ValueError("Authentication header values must use printable ASCII.")
                    cert, key = values["cert"], values["key"]
                    if (secret or cert or mode == "ipaws") and parts.scheme != "https":
                        raise ValueError("IPAWS and credentialed feeds require HTTPS.")
                    if (key and not cert) or any(not Path(path).is_absolute() for path in (cert, key) if path):
                        raise ValueError("Enter an absolute certificate path and optional private key path.")
                    interval = values["interval"]
                    lookback = values.get("lookback", "5")
                    if not interval.isascii() or not interval.isdecimal() or not 15 <= int(interval) <= 3600:
                        raise ValueError("The poll interval must be 15 to 3600 seconds.")
                    if not lookback.isascii() or not lookback.isdecimal() or not 1 <= int(lookback) <= 30:
                        raise ValueError("The maximum lookback must be 1 to 30 minutes.")
                    saved.update(url=url, interval=int(interval), lookback=int(lookback), auth_header=header,
                                 auth_value=secret, cert=cert, key=key)
            except ValueError as exc:
                error = str(exc)
            else:
                params = (values["name"], mode, int(enabled), groups, json.dumps(saved))
                if row:
                    last_poll = row["last_poll"] if saved.get("url") == config.get("url") else None
                    self.execute(
                        f"UPDATE {cap_inbound.TABLE} SET name=%s,mode=%s,enabled=%s,group_ids=%s,config=%s,"
                        "last_poll=%s WHERE id=%s", (*params, last_poll, row["id"]),
                    )
                else:
                    self.execute(
                        f"INSERT INTO {cap_inbound.TABLE} (name,mode,enabled,group_ids,config) VALUES (%s,%s,%s,%s,%s)",
                        params,
                    )
                return self.saved(page, user)

        def fields_html(fields):
            return "".join(
                f'<div class="row"><label for="cap-in-{key}">{label}</label><input class="control" '
                f'id="cap-in-{key}" name="{key}" type="{kind}" maxlength="{limit}" '
                f'value="{escape(str(values.get(key, "") if kind != "password" else ""))}"></div>'
                for key, label, kind, limit in fields
            )

        def checkbox(key, label, checked):
            return f'<label><input type="checkbox" name="{key}"{" checked" if checked else ""}> {label}</label>'

        error_html = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
        push_url = f'<p>API path <code>/cap/inbound-{row["id"]}</code></p>' if row and mode == "push" else ""
        options = '<option value="">Any severity</option>' + "".join(
            f'<option{" selected" if values.get("severity") == severity else ""}>{severity}</option>'
            for severity in cap_inbound.SEVERITIES
        )
        body = f'{error_html}{push_url}<form method="post" class="grid surface">{fields_html(endpoint_fields)}'
        if feed_fields:
            body += fields_html(feed_fields) + checkbox("any_area", "Allow alerts from any area", any_area)
            if config.get("auth_value"):
                body += checkbox("clear_auth", "Remove the saved authentication value", False)
        body += (
            f'{fields_html(filter_fields)}<div class="row"><label for="cap-in-severity">Minimum severity</label>'
            f'<select name="severity" id="cap-in-severity">{options}</select></div>'
            f'{checkbox("allow_audio", "Play CAP audio attachments", audio)}{fields_html(audio_fields)}'
            f'{checkbox("enabled", "Enable endpoint", enabled)}<button type="submit">Save Endpoint</button></form>'
        )
        return page(NAME, self.frame(body), "endpoints", user)

    def edit(self, request, page, user, row=None):
        ensure_schema(self.execute)
        values = {key: row[key] if row else "" for key in FIELDS}
        error = ""
        if request.method == "POST":
            values = {key: request.form.get(key, "").strip() for key in FIELDS}
            token = request.form.get("bearer_token", "").strip()
            if row and not token and "clear_token" not in request.form:
                token = row["bearer_token"]
            try:
                validate_config(values, token)
            except ValueError as exc:
                error = str(exc)
            else:
                params = tuple(values[key] for key in FIELDS) + (token,)
                if row:
                    self.execute(
                        f"UPDATE {TABLE} SET name=%s, url=%s, sender=%s, status=%s, bearer_token=%s WHERE id=%s",
                        (*params, row["id"]),
                    )
                else:
                    self.execute(
                        f"INSERT INTO {TABLE} (name, url, sender, status, bearer_token) VALUES (%s,%s,%s,%s,%s)",
                        params,
                    )
                return self.saved(page, user)
        error_html = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
        fields = "".join(
            f'<div class="row"><label for="cap-{key}">{label}</label>'
            f'<input class="control" id="cap-{key}" name="{key}" value="{escape(values[key])}" '
            f'type="{input_type}" maxlength="{limit}" required></div>'
            for key, label, input_type, limit in (
                ("name", "Endpoint name", "text", 120), ("url", "Destination URL", "url", 2048),
                ("sender", "CAP sender ID", "text", 255),
            )
        )
        options = "".join(
            f'<option{" selected" if values["status"] == status else ""}>{status}</option>'
            for status in ("Actual", "Test")
        )
        clear_token = ""
        if row and row["bearer_token"]:
            clear_token = '<label><input type="checkbox" name="clear_token"> Remove the saved bearer token</label>'
        body = (
            f'{error_html}<form method="post" class="grid surface">{fields}'
            f'<div class="row"><label for="cap-status">CAP status</label><select id="cap-status" '
            f'name="status">{options}</select></div>'
            '<div class="row"><label for="cap-bearer-token">Bearer token (optional)</label>'
            '<input class="control" id="cap-bearer-token" name="bearer_token" '
            'type="password" maxlength="4096" autocomplete="new-password"></div>'
            f'{clear_token}<button type="submit">Save Endpoint</button></form>'
        )
        return page(NAME, self.frame(body), "endpoints", user)

    @staticmethod
    def saved(page, user):
        return page(NAME, "<script>window.top.location.href='/admin/manage-endpoints'</script>"
                    '<p>Endpoint saved. <a target="_top" href="/admin/manage-endpoints">Return to Manage Endpoints</a>.</p>',
                    "endpoints", user)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Output:
    def __init__(self, query, execute, fetch_broadcast, ready, log):
        self.query = query
        self.execute = execute
        self.fetch_broadcast = fetch_broadcast
        self.ready = ready
        self.log = log
        self.requests = ThreadPoolExecutor(max_workers=8, thread_name_prefix="cap-endpoint")

    def count(self):
        ensure_schema(self.execute)
        return self.query(f"SELECT COUNT(*) AS total FROM {TABLE}")[0]["total"]

    def get_endpoint_status(self):
        ensure_schema(self.execute)
        rows = self.query(f"SELECT id, name FROM {TABLE} ORDER BY name, id")
        cap_inbound.ensure_schema(self.execute)
        sources = self.query(f"SELECT id, name, mode, enabled, last_poll FROM {cap_inbound.TABLE} ORDER BY name, id")
        input_types = {"push": "CAP Inbound Push", "feed": "CAP Feed Subscription", "ipaws": "IPAWS-OPEN Feed Subscription"}
        return {
            **module_info(),
            "endpoints": [
                {"id": f"cap-{row['id']}", "name": row["name"], "type": NAME,
                 "status": "Configured", "direction": "Output", "input_type": "Output",
                 "output_capable": True, "available": True, "capabilities": ["output"]}
                for row in rows
            ] + [
                {"id": f"inbound-{row['id']}", "name": row["name"], "type": input_types[row["mode"]],
                 "address": f"/cap/inbound-{row['id']}" if row["mode"] == "push" else "",
                 "status": ("Disabled" if not row["enabled"] else ("Configured" if row["mode"] == "push"
                            else (f"Last polled {row['last_poll']} UTC" if row["last_poll"] else "Waiting for first poll"))),
                 "direction": "Input", "input_type": "Input", "input_capable": True,
                 "output_capable": False, "available": bool(row["enabled"]), "capabilities": ["input"]}
                for row in sources
            ],
        }

    def handle_dispatch(self, action, stream_id, msg_id, targets, metadata=None):
        if action not in {"sendmsg", "prepare_audio", "prepare_livepage"}:
            return
        try:
            if action != "prepare_livepage" and msg_id:
                payload = metadata if metadata is not None else (self.fetch_broadcast(msg_id) or {})
                if payload.get("source_module") != cap.MODULE:
                    self.requests.submit(self.deliver, str(msg_id), targets, payload)
        finally:
            if action != "sendmsg":
                self.ready(cap.MODULE, stream_id)

    def deliver(self, identifier, targets, payload):
        try:
            ensure_schema(self.execute)
            if {"all", "0"}.intersection(targets):
                rows = self.query(f"SELECT * FROM {TABLE}")
            else:
                ids = [match[1] for target in targets if (match := TARGET_ID.fullmatch(target))]
                if not ids:
                    return
                placeholders = ", ".join(["%s"] * len(ids))
                rows = self.query(f"SELECT * FROM {TABLE} WHERE id IN ({placeholders})", tuple(ids))
        except Exception as exc:
            self.log(f"CAP endpoint lookup failed: {type(exc).__name__}")
            return
        for row in rows:
            try:
                body = cap.encode_alert(payload, identifier, row["sender"], row["status"])
                if body is None:
                    return
                headers = {"Content-Type": cap.CONTENT_TYPE}
                if row["bearer_token"]:
                    headers["Authorization"] = f"Bearer {row['bearer_token']}"
                request = Request(row["url"], data=body, headers=headers, method="POST")
                with build_opener(NoRedirects()).open(request, timeout=10) as response:
                    if not 200 <= response.status < 300:
                        self.log(f"CAP delivery to endpoint {row['id']} returned HTTP {response.status}")
            except (HTTPException, OSError, ValueError, TypeError) as exc:
                self.log(f"CAP delivery to endpoint {row['id']} failed: {type(exc).__name__}")

    def shutdown(self):
        self.requests.shutdown(wait=False, cancel_futures=True)
