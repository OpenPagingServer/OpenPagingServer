import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import threading
import wave
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from html import escape
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryFile
from uuid import uuid4

from active_broadcast_store import (
    finish_file_archive_expiration,
    pending_file_archive_expirations,
    track_file_archive_entry,
)
from srv.web.regional import RegionalPreferences, SETTING as REGIONAL_TIME_SETTING


MODULE = "savetofile"
NAME = "Save to File"
TABLE = "save_to_file_endpoints"
TARGET_ID = re.compile(r"file-([1-9][0-9]{0,19})")
FORMATS = ("txt", "xml", "json", "wav", "mp3")
TEXT_FORMATS = {"txt", "xml", "json"}
TIMESTAMP_STYLES = {
    "system": "Inherit from System",
    "iso": "ISO 8601",
    "12": "12-hour",
    "24": "24-hour",
}
EXPIRATION_MODES = {"edit": "Edit existing entry", "new": "New expiration entry"}
EXPIRATION_PLACEMENTS = {
    "top": "Top of file", "above": "Above the broadcast entry",
    "below": "Below the broadcast entry", "end": "End of file",
}
DEFAULTS = {"name": "", "folder": "", "filename": "broadcasts", "mode": "basic",
            "timestamp_style": "system", "show_product": True, "line_break": True,
            "on_expire": "edit", "expiration_placement": "top"}
FILENAME = re.compile(r'[^<>:"/\\|?*\x00-\x1f\x7f]{1,120}')
TXT_RECORD_END = re.compile(r' ENTRY_ID:"[0-9a-f]{32}"(?: EVENT:"expired"| EXPIRED:"[^"\r\n]*")?')
XML_INVALID = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_schema_lock = threading.Lock()
_schema_ready = False


def ensure_schema(execute):
    global _schema_ready
    with _schema_lock:
        if not _schema_ready:
            execute(
                f"CREATE TABLE IF NOT EXISTS {TABLE} ("
                "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, name VARCHAR(120) NOT NULL, "
                "format VARCHAR(4) NOT NULL, config TEXT NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )
            _schema_ready = True


def module_info():
    return {
        "module": MODULE, "name": NAME, "display_name": NAME, "input_type": "Output",
        "system_builtin": True, "enabled": True, "loaded": True, "trusted": True,
        "can_load": True, "input_capable": False, "output_capable": True,
    }


def folders():
    home = str(Path.home())
    options = {home: f"Home Folder: {home}"}
    for raw in os.getenv("SAVETOFILE_ADDITIONALPATHS", "").split(","):
        path = Path(raw.strip())
        if path.is_absolute():
            options.setdefault(str(path), str(path))
    return options


def writable_folder(value, allowed):
    if value not in allowed:
        raise ValueError("Folder is no longer configured.")
    path = Path(value).resolve()
    if not path.is_dir():
        raise ValueError("Folder is unavailable.")
    if not os.access(path, os.W_OK | os.X_OK):
        raise PermissionError("No write permission for this folder.")
    return path


def output_stem(filename, fmt):
    suffix = f".{fmt}"
    stem = filename[:-len(suffix)] if filename.lower().endswith(suffix) else filename
    if (not FILENAME.fullmatch(stem) or len(os.fsencode(stem)) > 210 or stem.endswith((" ", ".")) or
            PureWindowsPath(stem + suffix).is_reserved()):
        raise ValueError("Enter a valid file name.")
    return stem


def check_existing_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The output file must be a regular file.")
    if not os.access(path, os.R_OK | os.W_OK):
        raise PermissionError("No write permission for this file.")
    return True


def destination(config, fmt, allowed):
    folder = writable_folder(config["folder"], allowed)
    stem = output_stem(config["filename"], fmt)
    if fmt in TEXT_FORMATS:
        check_existing_file(folder / f"{stem}.{fmt}")
    return folder, stem


def destination_warning(config, fmt, allowed):
    try:
        destination(config, fmt, allowed)
    except (ValueError, PermissionError) as exc:
        return str(exc)
    except (OSError, RuntimeError):
        return "Folder is unavailable."
    return ""


class Editor:
    def __init__(self, query, execute, frame):
        self.query = query
        self.execute = execute
        self.frame = frame

    def forms(self):
        return {fmt: {"label": fmt.upper()} for fmt in FORMATS}

    def render_form(self, form_type, request, conn_factory, page, user):
        if form_type not in FORMATS:
            return page(NAME, "<p>Endpoint form not found.</p>", "endpoints", user, status=404)
        ensure_schema(self.execute)
        return self.edit(form_type, request, page, user)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        match = TARGET_ID.fullmatch(endpoint_id or "")
        if not match or action not in {"edit", "delete"}:
            return page(NAME, "<p>Invalid endpoint action.</p>", "endpoints", user, status=400)
        ensure_schema(self.execute)
        rows = self.query(f"SELECT * FROM {TABLE} WHERE id=%s", (match[1],))
        if not rows:
            return page(NAME, "<p>Endpoint not found.</p>", "endpoints", user, status=404)
        row = rows[0]
        if action == "edit":
            return self.edit(row["format"], request, page, user, row)
        if request.method == "POST":
            self.execute(f"DELETE FROM {TABLE} WHERE id=%s", (row["id"],))
            return self.saved(page, user)
        body = (
            '<form method="post" class="grid surface">'
            f'<p>Delete {escape(row["name"])}?</p>'
            '<button class="danger" type="submit">Delete Endpoint</button></form>'
        )
        return page(NAME, self.frame(body), "endpoints", user)

    def edit(self, fmt, request, page, user, row=None):
        allowed = folders()
        values = {**DEFAULTS, "folder": next(iter(allowed))}
        if row:
            values.update(json.loads(row["config"]), name=row["name"])
        error = ""
        if request.method == "POST":
            for key in ("name", "folder", "filename"):
                values[key] = request.form.get(key, "").strip()
            if fmt in TEXT_FORMATS:
                for key in ("mode", "timestamp_style", "on_expire", "expiration_placement"):
                    values[key] = request.form.get(key, DEFAULTS[key])
                values["show_product"] = "show_product" in request.form
                values["line_break"] = "line_break" in request.form
            try:
                if not 1 <= len(values["name"]) <= 120:
                    raise ValueError("Enter an endpoint name of up to 120 characters.")
                if values["folder"] not in allowed:
                    raise ValueError("Select a configured folder.")
                output_stem(values["filename"], fmt)
                if values["mode"] not in {"basic", "advanced"} or values["timestamp_style"] not in TIMESTAMP_STYLES:
                    raise ValueError("Select a broadcast format and timestamp style.")
                if values["on_expire"] not in EXPIRATION_MODES:
                    raise ValueError("Select what to do when a broadcast expires.")
                if values["expiration_placement"] not in EXPIRATION_PLACEMENTS:
                    raise ValueError("Select where to place the expiration entry.")
            except ValueError as exc:
                error = str(exc)
            else:
                config = json.dumps({key: value for key, value in values.items() if key != "name"})
                if row:
                    self.execute(f"UPDATE {TABLE} SET name=%s, config=%s WHERE id=%s",
                                 (values["name"], config, row["id"]))
                else:
                    self.execute(f"INSERT INTO {TABLE} (name, format, config) VALUES (%s, %s, %s)",
                                 (values["name"], fmt, config))
                return self.saved(page, user)

        def select(key, label, options, warnings=None):
            items = []
            for value, title in options.items():
                selected = " selected" if values[key] == value else ""
                warning = (warnings or {}).get(value, "")
                items.append(
                    f'<option value="{escape(value)}" data-warning="{escape(warning)}"{selected}>'
                    f'{escape(title)}{escape(f" ({warning})" if warning else "")}</option>'
                )
            return (f'<div class="row"><label for="file-{key}">{label}</label>'
                    f'<select id="file-{key}" name="{key}">{"".join(items)}</select></div>')

        def checkbox(key, label):
            return (
                '<label class="md-checkbox-container">'
                f'<input type="checkbox" name="{key}"{" checked" if values[key] else ""}>'
                f'<span class="md-checkmark"></span>{label}</label>'
            )

        choices = dict(allowed)
        if values["folder"] and values["folder"] not in choices:
            choices[values["folder"]] = values["folder"]
        warnings = {}
        for path in choices:
            try:
                writable_folder(path, allowed)
            except (ValueError, PermissionError) as exc:
                warnings[path] = str(exc)
            except (OSError, RuntimeError):
                warnings[path] = "Folder is unavailable."
        folder_warning = warnings.get(values["folder"], "")
        file_warning = destination_warning(values, fmt, allowed) if row or request.method == "POST" else ""
        if folder_warning == file_warning:
            file_warning = ""
        body = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
        body += '<form method="post" class="grid surface">'
        body += (
            '<div class="row"><label for="file-name">Endpoint name</label>'
            f'<input id="file-name" name="name" value="{escape(values["name"])}" maxlength="120" required></div>'
            f'{select("folder", "Folder", choices, warnings)}'
            '<div id="file-folder-warning" role="status" hidden></div>'
            '<div class="row"><label for="file-filename">File name</label>'
            f'<input id="file-filename" name="filename" value="{escape(values["filename"])}" required></div>'
        )
        if file_warning and file_warning != error:
            body += f'<p class="notice" role="status">{escape(file_warning)}</p>'
        if fmt in TEXT_FORMATS:
            body += select("mode", "Mode", {"basic": "Basic", "advanced": "Advanced"})
            body += f'<div id="file-product-option">{checkbox("show_product", "Show product name")}</div>'
            body += select("timestamp_style", "Timestamp style", TIMESTAMP_STYLES)
            body += select("on_expire", "On broadcast expire", EXPIRATION_MODES)
            placement = select("expiration_placement", "Expiration entry placement", EXPIRATION_PLACEMENTS)
            hidden = " hidden" if values["on_expire"] != "new" else ""
            body += f'<div id="file-expiration-placement"{hidden}>{placement}</div>'
        if fmt == "txt":
            body += checkbox("line_break", "Add line break between each entry")
        body += """<button type="submit">Save Endpoint</button></form>
<script>
const fileFolder = document.getElementById("file-folder");
const fileFolderWarning = document.getElementById("file-folder-warning");
function updateFolderWarning() {
    fileFolderWarning.textContent = fileFolder.selectedOptions[0]?.dataset.warning || "";
    fileFolderWarning.className = fileFolderWarning.textContent ? "notice" : "";
    fileFolderWarning.hidden = !fileFolderWarning.textContent;
}
fileFolder.addEventListener("change", updateFolderWarning);
updateFolderWarning();
const fileMode = document.getElementById("file-mode");
if (fileMode) {
    const productOption = document.getElementById("file-product-option");
    const updateMode = () => { productOption.hidden = fileMode.value === "advanced"; };
    fileMode.addEventListener("change", updateMode);
    updateMode();
}
const onExpire = document.getElementById("file-on_expire");
if (onExpire) {
    const placement = document.getElementById("file-expiration-placement");
    const updatePlacement = () => { placement.hidden = onExpire.value !== "new"; };
    onExpire.addEventListener("change", updatePlacement);
    updatePlacement();
}
</script>"""
        return page(NAME, self.frame(body), "endpoints", user)

    @staticmethod
    def saved(page, user):
        return page(NAME, "<script>window.top.location.href='/admin/manage-endpoints'</script>",
                    "endpoints", user)


def timestamp_text(issued, style, regional):
    if style == "iso":
        return issued.isoformat(timespec="seconds")
    if style in {"12", "24"}:
        regional = RegionalPreferences(regional.date_format, style)
    return regional.datetime_text(issued)


def broadcast_entry(config, payload, timestamp, product):
    short = str(payload.get("shortmessage") or "")
    long = str(payload.get("longmessage") or "")
    if config["mode"] == "advanced":
        return {
            "TIME": timestamp, "BROADCAST": payload.get("type") or "", "PRODUCTNAME": product,
            "HOST": socket.gethostname(), "SHORTMSG": short, "LONGMSG": long,
            "AUDIO": payload.get("audio") or "",
            **{key.upper(): value for key, value in payload.items()
               if key.lower() not in {"time", "broadcast", "productname", "host", "shortmsg", "longmsg",
                                      "shortmessage", "longmessage", "type", "audio"}},
        }
    entry = {"SHORTMSG": short}
    if long and long.startswith(short):
        entry["LONGMSG"] = long
    if config["show_product"]:
        entry["PRODUCTNAME"] = product
    entry["TIME"] = timestamp
    return entry


def json_value(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def txt_entry(entry, advanced):
    if advanced:
        fields = " ".join(f"{key}:{json_value(value)}" for key, value in entry.items())
        return f"~~ {fields} ~~"
    fields = [json_value(entry["SHORTMSG"])]
    if "LONGMSG" in entry:
        fields.append(json_value(entry["LONGMSG"]))
    if "PRODUCTNAME" in entry:
        fields.append(f"-{entry['PRODUCTNAME']}")
    fields.append(entry["TIME"])
    if "ENTRY_ID" in entry:
        fields.append(f'ENTRY_ID:{json_value(entry["ENTRY_ID"])}')
    return " ".join(fields)


def open_existing_file(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("The output file must be a regular file.")
    return os.fdopen(fd, encoding="utf-8", newline="")


def xml_field(record, key, value):
    field = ET.SubElement(record, "field", name=key)
    field.text = XML_INVALID.sub("\ufffd", value if isinstance(value, str) else json_value(value))


def xml_record(entry):
    record = ET.Element("broadcast")
    for key, value in entry.items():
        xml_field(record, key, value)
    return record


def expiration_index(placement, index, count):
    return {"above": index, "below": index + 1, "end": count}.get(placement, 0)


def expire_txt(previous, config, event, record_length=None):
    marker = f' ENTRY_ID:{json_value(event["ENTRY_ID"])}'
    entry_pos = previous.find(marker)
    if entry_pos < 0:
        return None
    marker_end = entry_pos + len(marker)
    event_marker = f'{marker} EVENT:"expired"'
    if previous.startswith(" EXPIRED:", marker_end) or event_marker in previous:
        return None
    if config["on_expire"] == "new":
        record = f'EXPIRED:{json_value(event["TIME"])}{event_marker}'
        advanced = config["mode"] == "advanced"
        if advanced:
            record = f"~~ {record} ~~"
        separator = "\n" if config["line_break"] else " "
        placement = config.get("expiration_placement", DEFAULTS["expiration_placement"])
        if placement == "end":
            return previous + separator + record
        if placement == "top":
            return record + separator + previous
        entry_end = marker_end + (3 if advanced and previous.startswith(" ~~", marker_end) else 0)
        if placement == "below":
            return previous[:entry_end] + separator + record + previous[entry_end:]
        entry_start = entry_end - record_length if record_length else -1
        if entry_start < 0 or not previous.startswith("~~ " if advanced else '"', entry_start):
            entry_start = 0
            for boundary in TXT_RECORD_END.finditer(previous, 0, entry_pos):
                end = boundary.end()
                if previous.startswith("~~ ", entry_start) and previous.startswith(" ~~", end):
                    end += 3
                entry_start = end + (2 if previous.startswith("\r\n", end) else 1)
        return previous[:entry_start] + record + separator + previous[entry_start:]
    return previous[:marker_end] + f' EXPIRED:{json_value(event["TIME"])}' + previous[marker_end:]


def write_text(path, fmt, config, entry, *, expiration=False, record_length=None):
    previous_file = open_existing_file(path) if check_existing_file(path) else nullcontext()
    temporary = None
    try:
        with previous_file as previous, NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False,
        ) as output:
            temporary = Path(output.name)
            if expiration and not previous:
                return
            placement = config.get("expiration_placement", DEFAULTS["expiration_placement"])
            if fmt == "txt":
                if expiration:
                    updated = expire_txt(previous.read(), config, entry, record_length)
                    if updated is None:
                        return
                    output.write(updated)
                else:
                    output.write(txt_entry(entry, config["mode"] == "advanced"))
                    if previous and os.fstat(previous.fileno()).st_size:
                        output.write("\n" if config["line_break"] else " ")
                        shutil.copyfileobj(previous, output)
            elif fmt == "json":
                entries = json.load(previous) if previous else []
                if not isinstance(entries, list):
                    raise ValueError("The JSON output file must contain an array.")
                if expiration:
                    matches = [(index, item) for index, item in enumerate(entries)
                               if isinstance(item, dict) and item.get("ENTRY_ID") == entry["ENTRY_ID"]]
                    if not matches or any(item.get("EVENT") == "expired" or "EXPIRED" in item for _, item in matches):
                        return
                    index, original = matches[0]
                    if config["on_expire"] == "edit":
                        original["EXPIRED"] = entry["TIME"]
                    else:
                        entries.insert(expiration_index(placement, index, len(entries)), entry)
                else:
                    entries.insert(0, entry)
                json.dump(entries, output, ensure_ascii=False, default=str, indent=2)
                output.write("\n")
            else:
                root = ET.parse(previous).getroot() if previous else ET.Element("broadcasts")
                if root.tag != "broadcasts":
                    raise ValueError("The XML output file must contain a broadcasts element.")
                if expiration:
                    matches = [(index, record) for index, record in enumerate(root)
                               if record.tag == "broadcast" and
                               record.findtext("field[@name='ENTRY_ID']") == entry["ENTRY_ID"]]
                    if not matches or any(record.findtext("field[@name='EVENT']") == "expired" or
                                          record.find("field[@name='EXPIRED']") is not None for _, record in matches):
                        return
                    index, original = matches[0]
                    if config["on_expire"] == "edit":
                        xml_field(original, "EXPIRED", entry["TIME"])
                    else:
                        root.insert(expiration_index(placement, index, len(root)), xml_record(entry))
                else:
                    root.insert(0, xml_record(entry))
                ET.indent(root)
                output.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                output.write(ET.tostring(root, encoding="unicode") + "\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class AudioCapture:
    def __init__(self, rows, started, metadata, mulaw_samples):
        self.rows = rows
        self.started = started
        self.mulaw_samples = mulaw_samples if metadata.get("audio_sample_width") == 1 else None
        self.source = TemporaryFile()
        self.writer = wave.open(self.source, "wb")
        self.writer.setnchannels(metadata["audio_channels"])
        self.writer.setsampwidth(2)
        self.writer.setframerate(metadata["audio_sample_rate"])
        self.has_audio = False

    def write(self, chunk):
        if self.mulaw_samples is not None:
            chunk = b"".join(map(self.mulaw_samples.__getitem__, chunk))
        self.writer.writeframesraw(chunk)
        self.has_audio = True

    def close(self):
        try:
            self.writer.close()
        finally:
            self.source.close()


def write_audio(path, fmt, source):
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
    try:
        source.seek(0)
        if fmt == "wav":
            with temporary.open("wb") as output:
                shutil.copyfileobj(source, output)
        else:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "wav", "-i", "pipe:0",
                 "-c:a", "libmp3lame", "-f", "mp3", str(temporary)],
                stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=300,
            )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Output:
    def __init__(self, query, execute, fetch_broadcast, ready, failed, log, mulaw_samples):
        self.query = query
        self.execute = execute
        self.fetch_broadcast = fetch_broadcast
        self.ready = ready
        self.failed = failed
        self.log = log
        self.mulaw_samples = mulaw_samples
        self.streams = {}
        self.lock = threading.Lock()
        self.text_jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="save-to-file-text")
        self.audio_jobs = ThreadPoolExecutor(max_workers=2, thread_name_prefix="save-to-file-audio")
        self.expiration_job = None

    def count(self):
        ensure_schema(self.execute)
        return self.query(f"SELECT COUNT(*) AS total FROM {TABLE}")[0]["total"]

    def get_endpoint_status(self):
        ensure_schema(self.execute)
        allowed = folders()
        endpoints = []
        for row in self.query(f"SELECT * FROM {TABLE} ORDER BY name, id"):
            config = json.loads(row["config"])
            warning = destination_warning(config, row["format"], allowed)
            endpoints.append({
                "id": f"file-{row['id']}", "name": row["name"], "type": row["format"].upper(),
                "address": config["folder"], "status": warning or "Configured",
                "status_state": "offline" if warning else "online",
                "direction": "Output", "input_type": "Output", "output_capable": True,
                "available": not warning, "capabilities": ["output"],
            })
        return {**module_info(), "endpoints": endpoints}

    def selected_rows(self, targets):
        ensure_schema(self.execute)
        if {"all", "0"}.intersection(targets):
            return self.query(f"SELECT * FROM {TABLE}")
        ids = tuple(match[1] for target in targets if (match := TARGET_ID.fullmatch(target)))
        if not ids:
            return []
        placeholders = ", ".join(["%s"] * len(ids))
        return self.query(f"SELECT * FROM {TABLE} WHERE id IN ({placeholders})", ids)

    def handle_dispatch(self, action, stream_id, msg_id, targets, metadata=None):
        if action not in {"sendmsg", "prepare_audio", "prepare_livepage"}:
            return
        started = datetime.now().astimezone()
        allowed = folders()
        text_rows, audio_rows = [], []
        for row in self.selected_rows(targets):
            if action == "sendmsg" and row["format"] not in TEXT_FORMATS:
                continue
            config = json.loads(row["config"])
            warning = destination_warning(config, row["format"], allowed)
            if warning:
                self.log(f"Save to File endpoint {row['id']}: {warning}")
                continue
            (text_rows if row["format"] in TEXT_FORMATS else audio_rows).append((row, config))
        metadata = metadata or {}
        if text_rows:
            identifier = stream_id if action == "prepare_livepage" else msg_id
            payload = {**(self.fetch_broadcast(identifier) or {}), **metadata} if identifier else dict(metadata)
            if action == "prepare_livepage":
                payload.setdefault("type", {
                    "linein": "Line-in", "multicast_linein": "Multicast Line-in",
                    "night_ringer": "Night Ringer",
                }.get(payload.get("runtime_kind"), "Page"))
                payload.setdefault("broadcast_id", stream_id)
                payload.setdefault("groups", msg_id)
            elif msg_id:
                payload.setdefault("broadcast_id", msg_id)
            self.text_jobs.submit(self.deliver_text, text_rows, payload, started)
        if action == "sendmsg":
            return
        if audio_rows:
            capture = AudioCapture(audio_rows, started, metadata, self.mulaw_samples)
            with self.lock:
                self.streams[stream_id] = capture
        (self.ready if text_rows or audio_rows else self.failed)(MODULE, stream_id)

    def deliver_text(self, rows, payload, started):
        try:
            settings = self.query(
                "SELECT parameter, value FROM systemsettings WHERE parameter IN (%s, %s)",
                ("product_name", REGIONAL_TIME_SETTING),
            )
            settings = {row["parameter"]: row["value"] for row in settings}
        except Exception as exc:
            self.log(f"Save to File settings lookup failed: {exc}")
            settings = {}
        product = settings.get("product_name") or "Open Paging Server"
        regional = RegionalPreferences.from_value(settings.get(REGIONAL_TIME_SETTING))
        try:
            issued = datetime.fromisoformat(str(payload.get("issued") or "")).astimezone()
        except ValueError:
            issued = started
        allowed = folders()
        broadcast_id = str(payload.get("broadcast_id") or payload.get("id") or "")
        for row, config in rows:
            try:
                fmt = row["format"]
                folder, stem = destination(config, fmt, allowed)
                timestamp = timestamp_text(issued, config["timestamp_style"], regional)
                entry = broadcast_entry(config, payload, timestamp, product)
                if broadcast_id:
                    entry_id = uuid4().hex
                    entry["ENTRY_ID"] = entry_id
                    archive = {"format": fmt, "config": config, "regional": regional.to_value(), "endpoint_id": row["id"]}
                    if fmt == "txt":
                        archive["record_length"] = len(txt_entry(entry, config["mode"] == "advanced"))
                    track_file_archive_entry(broadcast_id, entry_id, archive)
                write_text(folder / f"{stem}.{fmt}", fmt, config, entry)
            except (OSError, RuntimeError, ValueError, ET.ParseError, sqlite3.Error) as exc:
                self.log(f"Save to File endpoint {row['id']}: {exc}")

    def poll_expirations(self):
        if self.expiration_job is None or self.expiration_job.done():
            self.expiration_job = self.text_jobs.submit(self.deliver_expirations)

    def deliver_expirations(self):
        try:
            pending = pending_file_archive_expirations()
            if not pending:
                return
            ensure_schema(self.execute)
            allowed = folders()
            settings = {row["id"]: json.loads(row["config"])
                        for row in self.query(f"SELECT id, config FROM {TABLE}")}
            for row in pending:
                archive = json.loads(row["archive"])
                config = archive["config"]
                current = settings.get(archive["endpoint_id"], {})
                for key in ("on_expire", "expiration_placement"):
                    config[key] = current.get(key, config.get(key, DEFAULTS[key]))
                fmt = archive["format"]
                try:
                    folder, stem = destination(config, fmt, allowed)
                    regional = RegionalPreferences.from_value(archive["regional"])
                    expired_at = datetime.fromtimestamp(row["expired_at"]).astimezone()
                    event = {
                        "EVENT": "expired", "ENTRY_ID": row["entry_id"],
                        "TIME": timestamp_text(expired_at, config["timestamp_style"], regional),
                    }
                    write_text(folder / f"{stem}.{fmt}", fmt, config, event, expiration=True,
                               record_length=archive.get("record_length"))
                except (OSError, RuntimeError, ValueError, ET.ParseError) as exc:
                    self.log(f"Save to File endpoint {archive['endpoint_id']}: {exc}")
                    finish_file_archive_expiration(row["entry_id"], retry=True)
                else:
                    finish_file_archive_expiration(row["entry_id"])
        except Exception as exc:
            self.log(f"Save to File expiration processing failed: {exc}")

    def receive_audio(self, chunk, stream_id):
        with self.lock:
            capture = self.streams.get(stream_id)
            if capture is not None:
                try:
                    capture.write(chunk)
                except (OSError, wave.Error):
                    self.streams.pop(stream_id)
                    capture.close()
                    raise

    def end_stream(self, stream_id):
        with self.lock:
            capture = self.streams.pop(stream_id, None)
        if capture is None:
            return
        if capture.has_audio:
            self.audio_jobs.submit(self.deliver_audio, capture)
        else:
            capture.close()

    def deliver_audio(self, capture):
        try:
            capture.writer.close()
            allowed = folders()
            timestamp = capture.started.strftime("%Y%m%d-%H%M%S-%f")
            for row, config in capture.rows:
                try:
                    fmt = row["format"]
                    folder, stem = destination(config, fmt, allowed)
                    path = folder / f"{stem}-{timestamp}.{fmt}"
                    if path.exists():
                        path = folder / f"{stem}-{timestamp}-{uuid4().hex[:8]}.{fmt}"
                    write_audio(path, fmt, capture.source)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    self.log(f"Save to File endpoint {row['id']}: {exc}")
        except (OSError, wave.Error) as exc:
            self.log(f"Save to File audio capture: {exc}")
        finally:
            capture.source.close()

    def shutdown(self):
        self.text_jobs.shutdown(wait=False)
        self.audio_jobs.shutdown(wait=False)
        with self.lock:
            for capture in self.streams.values():
                capture.close()
            self.streams.clear()
