"""Configured CAP receivers, feed subscriptions and audio resources."""

import base64
import hashlib
import json
import os
import re
import ssl
import subprocess
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from active_broadcast_store import RUNTIME_DIR, mark_active_broadcast_delivery
from broadcasts import create_broadcast_record, history_update_delivery, insert_prepared_broadcast
from group_features import apply_all_recipients_policy
from srv import cap

TABLE = "cap_inbound_endpoints"
RECEIPTS = "cap_alert_receipts"
INPUT_ID = re.compile(r"inbound-([1-9][0-9]{0,19})")
AUDIO_ID = re.compile(r"cap-audio/([0-9a-f]{64}\.wav)")
AUDIO_DIR = RUNTIME_DIR / "cap-audio"
AUDIO_BYTES = 5 * 1024 * 1024
FEED_BYTES = 24 * 1024 * 1024
ATOM = "{http://www.w3.org/2005/Atom}"
ALERT = f"{{{cap.NAMESPACE}}}alert"
IPAWS_FEED = "{http://gov.fema.ipaws.services/feed}alerts"
AUDIO_FORMATS = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
                 "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/ogg": "ogg"}
SEVERITIES = ("Minor", "Moderate", "Severe", "Extreme")
_schema_lock = threading.Lock()
_schema_ready = False


def ensure_schema(execute):
    global _schema_ready
    with _schema_lock:
        if _schema_ready:
            return
        execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE} ("
            "id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, name VARCHAR(120) NOT NULL, "
            "mode VARCHAR(16) NOT NULL, enabled TINYINT NOT NULL, group_ids TEXT NOT NULL, "
            "config TEXT NOT NULL, last_poll DATETIME NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        execute(
            f"CREATE TABLE IF NOT EXISTS {RECEIPTS} ("
            "receipt_id CHAR(64) PRIMARY KEY, broadcast_id VARCHAR(100) NOT NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        _schema_ready = True


def endpoint(query, row_id):
    rows = query(f"SELECT * FROM {TABLE} WHERE id=%s", (row_id,))
    return rows[0] if rows else None


def configured_groups(query, value):
    groups, _ = apply_all_recipients_policy(value)
    selected = groups.split(".") if groups else []
    if not selected or "0" in selected or not all(re.fullmatch(r"[1-9][0-9]{0,19}", item) for item in selected):
        raise ValueError("Enter one or more explicit recipient group IDs.")
    placeholders = ", ".join(["%s"] * len(selected))
    rows = query(f"SELECT id FROM `groups` WHERE id IN ({placeholders})", tuple(selected))
    if {str(row["id"]) for row in rows} != set(selected):
        raise ValueError("One or more recipient groups no longer exist.")
    return groups


def usable_url(value):
    try:
        parts = urlsplit(value)
        if (not value.isascii() or len(value) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value)
                or parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None or "#" in value or parts.port == 0):
            raise ValueError
        return parts
    except ValueError:
        raise ValueError("Enter a complete HTTP or HTTPS URL without embedded credentials or a fragment.") from None


def origin(value):
    parts = usable_url(value)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download(url, limit, headers=None, context=None):
    usable_url(url)
    opener = build_opener(NoRedirects(), HTTPSHandler(context=context))
    with opener.open(Request(url, headers=headers or {}), timeout=10) as response:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("CAP response exceeds the configured size limit")
        return data


def resolve_audio(value):
    match = AUDIO_ID.fullmatch(value)
    if match:
        file = AUDIO_DIR / match[1]
        return file if file.is_file() else None


def import_audio(resources, config, base_url, log):
    allowed = {origin(value) for value in config.get("audio_origins", [])}
    for media_type, uri, encoded in resources:
        audio_format = AUDIO_FORMATS.get(media_type)
        if not audio_format:
            continue
        try:
            if encoded:
                data = base64.b64decode("".join(encoded.split()), validate=True)
            elif uri:
                url = urljoin(base_url, uri)
                if origin(url) not in allowed:
                    continue
                data = download(url, AUDIO_BYTES)
            else:
                continue
            if not data or len(data) > AUDIO_BYTES:
                continue
            key = hashlib.sha256(audio_format.encode("ascii") + data).hexdigest()
            filename = f"{key}.wav"
            AUDIO_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = AUDIO_DIR / filename
            if not path.is_file():
                audio = subprocess.run(
                    ["ffmpeg", "-v", "error", "-protocol_whitelist", "pipe", "-f", audio_format, "-i", "pipe:0",
                     "-vn", "-t", "120", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1"],
                    input=data, capture_output=True, timeout=15, check=True,
                ).stdout
                if not audio:
                    continue
                with tempfile.NamedTemporaryFile(dir=AUDIO_DIR, delete=False) as tmp:
                    temporary = Path(tmp.name)
                    try:
                        with wave.open(tmp, "wb") as wav:
                            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                            wav.writeframes(audio)
                        tmp.close()
                        os.replace(temporary, path)
                    finally:
                        tmp.close()
                        temporary.unlink(missing_ok=True)
            os.utime(path, None)
            return f"cap-audio/{filename}"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log(f"CAP audio resource could not be imported: {type(exc).__name__}")
    return ""


def ingest(alert, row, groups, connect, ensure_broadcast_schema, log, *, user=None, base_url=""):
    config = json.loads(row["config"])
    audio_resources = []

    def collect_audio(resources):
        audio_resources.extend(resources)

    kind, identity, references, values, expires = cap.parse_alert(
        alert, config, collect_audio if config.get("allow_audio") else None,
    )

    def receipt_id(message_identity):
        key = [f"endpoint:{row['id']}", sorted(groups.split(".")), message_identity]
        return hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()

    if values:
        ensure_broadcast_schema()
    conn = connect()
    try:
        with conn.cursor() as cur:
            key = receipt_id(identity)
            broadcast_id = key if values else ""
            cur.execute(
                f"INSERT IGNORE INTO {RECEIPTS} (receipt_id, broadcast_id) VALUES (%s,%s)",
                (key, broadcast_id),
            )
            if cur.rowcount != 1:
                cur.execute(f"SELECT broadcast_id FROM {RECEIPTS} WHERE receipt_id=%s", (key,))
                return kind, identity[1], cur.fetchone()["broadcast_id"], False
            referenced_ids = []
            if references:
                keys = [receipt_id(reference) for reference in references]
                placeholders = ", ".join(["%s"] * len(keys))
                cur.execute(
                    f"SELECT broadcast_id FROM {RECEIPTS} WHERE receipt_id IN ({placeholders}) "
                    "AND broadcast_id <> ''", tuple(keys),
                )
                referenced_ids = [previous["broadcast_id"] for previous in cur.fetchall()]
                if not referenced_ids:
                    raise cap.FilteredAlert("No referenced CAP broadcast was found for this endpoint and group selection")
            if values:
                if audio_resources:
                    audio = import_audio(audio_resources, config, base_url, log)
                    if audio:
                        values.update(type="text+audio", audio=audio)
                record = create_broadcast_record(
                    {**values, "id": broadcast_id, "sender_user_id": (user or {}).get("user_id")},
                    groups=groups, sender=(user or {}).get("username") or row["name"][:100],
                )
                record["expires"] = expires
                insert_prepared_broadcast(cur, record)
            if referenced_ids:
                for previous in referenced_ids:
                    mark_active_broadcast_delivery(previous, "expired")
                history_update_delivery(cur, referenced_ids, "expired")
        conn.commit()
        return kind, identity[1], broadcast_id, True
    finally:
        conn.close()


def feed_url(row, config, started):
    url = config["url"]
    if row["mode"] != "ipaws":
        return url
    last = row.get("last_poll")
    lower = started - timedelta(minutes=config["lookback"])
    cursor = max(last.replace(tzinfo=timezone.utc) - timedelta(seconds=10), lower) if last else lower
    return url.replace("{since}", cursor.strftime("%Y-%m-%dT%H:%M:%SZ"))


def feed_alerts(data, url, headers, context):
    root = cap.parse_xml(data)
    if root.tag == ALERT:
        return [root]
    if root.tag not in {ATOM + "feed", IPAWS_FEED, "alerts"}:
        raise ValueError("Expected a CAP alert, CAP alert collection or Atom feed")
    alerts = root.findall(ALERT)
    if root.tag == ATOM + "feed":
        links = {}
        for entry in root.findall(ATOM + "entry"):
            embedded = entry.findall(ALERT) + entry.findall(f"{ATOM}content/{ALERT}")
            if embedded:
                alerts.extend(embedded)
                continue
            for link in entry.findall(ATOM + "link"):
                href = link.get("href") or ""
                media = link.get("type", "").partition(";")[0].lower()
                if href and (media in {cap.CONTENT_TYPE, "application/cap+xml", "application/xml"}
                             or (not media and link.get("rel", "alternate") in {"alternate", "related"})):
                    target = urljoin(url, href)
                    try:
                        same_origin = origin(target) == origin(url)
                    except ValueError:
                        continue
                    if same_origin:
                        links[target] = None
                        break
        if len(links) > 100:
            raise ValueError("CAP Atom feed contains too many alert links")
        for link in links:
            try:
                alert = cap.parse_xml(download(link, cap.MAX_BODY, headers, context))
            except HTTPError as exc:
                if exc.code in {403, 404, 410}:
                    continue
                raise
            if alert.tag == ALERT:
                alerts.append(alert)
    return sorted(alerts, key=_sent_order)


def _sent_order(alert):
    try:
        return cap.timestamp(alert.findtext("sent", "", cap.NS))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


class Poller:
    def __init__(self, query, execute, connect, ensure_broadcast_schema, log):
        self.query = query
        self.execute = execute
        self.connect = connect
        self.ensure_broadcast_schema = ensure_broadcast_schema
        self.log = log
        self.end = threading.Event()
        self.workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cap-feed")
        self.jobs = {}

    def start(self):
        threading.Thread(target=self.run, name="cap-subscriptions", daemon=True).start()

    def shutdown(self):
        self.end.set()
        self.workers.shutdown(wait=False, cancel_futures=True)

    def run(self):
        next_cleanup = 0
        while not self.end.is_set():
            try:
                now = time.monotonic()
                ensure_schema(self.execute)
                rows = self.query(f"SELECT * FROM {TABLE} WHERE enabled=1 AND mode IN ('feed','ipaws')")
                for row in rows:
                    if self.end.is_set():
                        return
                    due, future = self.jobs.get(row["id"], (0, None))
                    if now >= due and (future is None or future.done()):
                        seconds = json.loads(row["config"])["interval"]
                        self.jobs[row["id"]] = (now + seconds, self.workers.submit(self.poll, row))
                live = {row["id"] for row in rows}
                self.jobs = {key: job for key, job in self.jobs.items() if key in live or not job[1].done()}
                if now >= next_cleanup:
                    next_cleanup = now + 3600
                    for audio in AUDIO_DIR.glob("*.wav"):
                        try:
                            if audio.stat().st_mtime < time.time() - 2 * 86400:
                                audio.unlink(missing_ok=True)
                        except OSError:
                            continue
            except Exception as exc:
                if not self.end.is_set():
                    self.log(f"CAP subscription scheduler error: {type(exc).__name__}")
            self.end.wait(5)

    def poll(self, row):
        started = datetime.now(timezone.utc)
        try:
            config = json.loads(row["config"])
            url = feed_url(row, config, started)
            headers = {"Accept": f"{cap.CONTENT_TYPE}, application/atom+xml, application/xml"}
            if config.get("auth_header"):
                headers[config["auth_header"]] = config["auth_value"]
            context = None
            if config.get("cert"):
                context = ssl.create_default_context()
                context.load_cert_chain(config["cert"], config.get("key") or None, password=lambda: b"")
            alerts = feed_alerts(download(url, FEED_BYTES, headers, context), url, headers, context)
            fresh = endpoint(self.query, row["id"])
            if (self.end.is_set() or not fresh or not fresh["enabled"] or any(
                fresh[key] != row[key] for key in ("mode", "group_ids", "config")
            )):
                return
            groups = configured_groups(self.query, row["group_ids"])
            for alert in alerts:
                try:
                    ingest(alert, row, groups, self.connect, self.ensure_broadcast_schema, self.log, base_url=url)
                except cap.FilteredAlert:
                    continue
                except ValueError as exc:
                    self.log(f"CAP feed endpoint {row['id']} skipped a message: {exc}")
            self.execute(
                f"UPDATE {TABLE} SET last_poll=%s WHERE id=%s AND enabled=1 AND mode=%s AND config=%s",
                (started.replace(tzinfo=None), row["id"], row["mode"], row["config"]),
            )
        except Exception as exc:
            self.log(f"CAP feed endpoint {row['id']} poll failed: {type(exc).__name__}")
