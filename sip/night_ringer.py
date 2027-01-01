import contextlib
import functools
import logging
import math
import queue
import re
import struct
import threading
import time
import uuid
from datetime import datetime
from xml.etree import ElementTree

from sip import night_ringer_schedule

MODULE = "nightringer"
NAME = "Night Ringer"
DESCRIPTION = "Extend phone ringing to paging speakers"
RUNTIME_KIND = "night_ringer"
TRUNK_EXTENSION = "trunk-extension"
TRUNK_BLF = "trunk-blf"
CUCM_BLF_WARNING = (
    "CUCM does not support showing a ringing state to trunks for BLFs. "
    "Because it uses RFC 3856 (Presence) which does not natively expose ringing state. "
    "Instead, use a trunk extension trigger and add it to a hunt group you would like to use with the night ringer."
)
NUMBER = re.compile(r"(?=.{1,100}$)[+]?[0-9A-Za-z*#_.-]+")
TONES = {
    "1": (380, 10, 0.80, 1.40),
    "2": (440, 12, 0.65, 1.15),
    "3": (510, 14, 0.54, 0.98),
    "4": (590, 16, 0.46, 0.80),
    "5": (680, 18, 0.38, 0.66),
    "6": (780, 20, 0.30, 0.52),
    "7": (900, 22, 0.24, 0.40),
    "8": (1040, 24, 0.18, 0.30),
}
US_CADENCE = ((2000, 4000),)
BELLCORE_CADENCES = {
    1: US_CADENCE,
    2: ((800, 400), (800, 4000)),
    3: ((400, 200), (400, 200), (800, 4000)),
    4: ((300, 200), (1000, 200), (300, 4000)),
    5: ((500, 500),),
    6: ((200, 400), (200, 400), (200, 4000)),
    7: ((400, 200), (400, 200), (400, 4000)),
    8: ((250, 9750),),
}
CUCM_CADENCES = {1: ((1000, 3000),), 2: ((400, 200), (400, 1000))}
logger = logging.getLogger(__name__)


class CucmBlfRejected(ValueError):
    pass


def sender_name(name):
    return f"{NAME} ({name})" if name else NAME


def extension_cadence(alert_info, cucm=False):
    value = alert_info or ""
    match = re.search(r"Bellcore-dr([1-8])(?![0-9])", value, re.I) or re.search(r"Bellcore-r([1-8])(?![0-9])", value, re.I)
    if not match:
        return US_CADENCE
    pattern = int(match[1])
    return (CUCM_CADENCES if cucm else {}).get(pattern, BELLCORE_CADENCES[pattern])


@functools.lru_cache(maxsize=1)
def ensure_schema():
    from endpoints import pymysql, sip_execute, sip_query_all

    sip_execute("""CREATE TABLE IF NOT EXISTS night_ringers (
        id INT AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(100) NOT NULL,
        trunk_id INT NOT NULL,
        number VARCHAR(100) NOT NULL,
        destination TEXT NOT NULL,
        ringtone VARCHAR(255) NOT NULL,
        active_schedule MEDIUMTEXT DEFAULT NULL,
        disabled TINYINT(1) NOT NULL DEFAULT 0,
        extension_route_id INT DEFAULT NULL,
        ring_time_limit INT UNSIGNED DEFAULT NULL
    )""")
    columns = {column["Field"]: column["Type"].lower() for column in sip_query_all("SHOW COLUMNS FROM night_ringers")}
    if columns.get("destination") == "varchar(100)":
        sip_execute("ALTER TABLE night_ringers MODIFY COLUMN destination TEXT NOT NULL")
    for column, definition in (
        ("active_schedule", "MEDIUMTEXT DEFAULT NULL"),
        ("disabled", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("extension_route_id", "INT DEFAULT NULL"),
        ("ring_time_limit", "INT UNSIGNED DEFAULT NULL"),
    ):
        if column in columns:
            continue
        try:
            sip_execute(f"ALTER TABLE night_ringers ADD COLUMN {column} {definition}")
        except pymysql.err.OperationalError as exc:
            if exc.args[0] != 1060:
                raise


def rows():
    from endpoints import sip_query_all

    ensure_schema()
    return sip_query_all("SELECT * FROM night_ringers ORDER BY id")


def parameter(header, key):
    match = re.search(rf"(?:^|;)\s*{key}=([^;\s]+)", header or "", re.I)
    return match[1] if match else ""


def dialog_status(body, dialogs):
    if len(body) > 65536 or "<!DOCTYPE" in body.upper():
        raise ValueError("Invalid BLF notification.")
    root = ElementTree.fromstring(body)
    if root.tag.split("}")[-1] != "dialog-info":
        raise ValueError("Invalid BLF notification.")
    previous = dialogs.copy()
    known_calls = {call_id: key for _, _, call_id, key in previous.values() if call_id}
    if root.get("state") != "partial":
        dialogs.clear()
    for dialog in root.findall("{*}dialog"):
        identifier = dialog.get("id", "")
        state = dialog.findtext("{*}state", "").strip().lower()
        if state in {"", "terminated"}:
            dialogs.pop(identifier, None)
        else:
            _, direction, old_call_id, old_key = previous.get(identifier, (None, None, None, None))
            call_id = dialog.get("call-id") or old_call_id
            if old_call_id and call_id != old_call_id:
                direction, old_key = None, None
            key = known_calls.setdefault(call_id, old_key or ("call", call_id)) if call_id else ("dialog", identifier)
            dialogs[identifier] = (state, dialog.get("direction") or direction, call_id, key)
    if dialog_call_ids(dialogs)[1]:
        return "Ringing"
    return "In Use" if dialogs else "Idle"


def dialog_call_ids(dialogs):
    calls = set()
    ringing = set()
    for state, direction, _, key in dialogs.values():
        calls.add(key)
        if state == "early" and direction != "initiator":
            ringing.add(key)
    return calls, ringing


class Subscription:
    def __init__(self, server, trunk_id, number):
        self.server = server
        trunk = server.fetch_trunk_row(trunk_id)
        if not trunk or trunk.get("speaker_delay") is not None:
            raise ValueError("Trunk not found.")
        self.route, state = server.choose_outbound_route(trunk)
        if not self.route:
            raise ValueError("Trunk is unavailable.")
        self.own_connection = state is None
        self.state = state if state is not None else dict(id=trunk_id, conn=None, send_lock=threading.Lock())
        self.username = str(trunk.get("username") or "").strip()
        self.password = str(trunk.get("password") or "")
        self.nat_mode = trunk.get("outbound_nat")
        self.target = server.target_uri_for_number(number, self.route)
        self.peer_ips = server.resolve_host_ips(self.route["host"])
        self.call_id = uuid.uuid4().hex
        self.tag = uuid.uuid4().hex[:12]
        self.remote_tag = ""
        self.remote_target = ""
        self.routes = server.initial_route_headers(self.route)
        self.cseq = 0
        self.notify_cseq = 0
        self.notify_lock = threading.Lock()
        self.notifications = queue.Queue()
        self.dialogs = {}
        self.auth = None

    def request(self, expires):
        server = self.server
        target = self.remote_target or self.target
        self.cseq += 1
        transport = self.route["transport"]
        ip, port = server.local_signaling_address(self.route, self.state, nat_mode=self.nat_mode)
        user = self.username or "openpagingserver"
        identity = server.target_uri_for_number(user, self.route)
        contact = f"<sip:{user}@{ip}:{port};{server.sip_contact_transport_param(transport)}>"
        cseq = f"{self.cseq} SUBSCRIBE"
        to = f"<{self.target}>" + (f";tag={self.remote_tag}" if self.remote_tag else "")
        lines = [
            f"SUBSCRIBE {target} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {ip}:{port};branch=z9hG4bK{uuid.uuid4().hex}{server.sip_via_params(transport)}",
            f"From: <{identity}>;tag={self.tag}", f"To: {to}", f"Contact: {contact}",
            f"Call-ID: {self.call_id}", f"CSeq: {cseq}", "Max-Forwards: 70",
            "Event: dialog", "Accept: application/dialog-info+xml", f"Expires: {expires}", "User-Agent: OpenPagingServer",
        ]
        lines.extend(f"Route: {route}" for route in self.routes)
        if self.auth and self.username:
            challenge, proxy = self.auth
            auth_header = server.build_digest_header(challenge, self.username, self.password, "SUBSCRIBE", target, proxy=proxy)
            if auth_header:
                lines.append(auth_header)
        return cseq, "\r\n".join([*lines, "Content-Length: 0", "", ""])

    def subscribe(self, expires=300):
        for _ in range(3):
            cseq, request = self.request(expires)
            txn = self.server.start_client_transaction(self.call_id, cseq)
            try:
                timeouts = (0.5, 1, 2.5) if self.route["transport"] == "udp" else (4,)
                for timeout in timeouts:
                    self.server.send_trunk_payload(self.state, self.route, request)
                    response, _ = self.server.wait_for_final_response(txn, timeout)
                    if response:
                        break
            finally:
                self.server.finish_client_transaction(self.call_id, cseq)
            if not response:
                raise ValueError("No response to BLF subscription.")
            code = response["status_code"]
            headers = response["headers"]
            if code in {401, 407}:
                proxy = code == 407
                challenge = headers.get("proxy-authenticate" if proxy else "www-authenticate")
                if challenge and self.username and self.auth != (challenge, proxy):
                    self.auth = challenge, proxy
                    continue
            if code == 423:
                minimum = headers.get("min-expires", "")
                if minimum.isdecimal() and expires < int(minimum):
                    expires = int(minimum)
                    continue
            if not 200 <= code < 300:
                if code == 489 and self.server.cisco_cucm_response(response):
                    raise CucmBlfRejected("BLF subscription failed (SIP 489).")
                if code in {404, 410, 604}:
                    raise ValueError("BLF number not found.")
                raise ValueError(f"BLF subscription failed (SIP {code}).")
            self.remote_tag = parameter(response.get("to"), "tag") or self.remote_tag
            contact = self.server.sip_uri_from_header(headers.get("contact", ""))
            if re.fullmatch(r"sips?:[^\s<>]+", contact, re.I):
                self.remote_target = contact
            if response.get("record_routes"):
                self.routes = list(reversed(response["record_routes"]))
            accepted = headers.get("expires", "")
            return int(accepted) if accepted.isdecimal() else expires
        raise ValueError("BLF subscription failed.")

    def notify(self, headers, body, addr):
        get = lambda key: self.server.get_first(headers, key) or ""
        cseq = re.fullmatch(r"(\d+)\s+NOTIFY", get("CSeq"), re.I)
        tag = parameter(get("From"), "tag")
        if addr[0] not in self.peer_ips or parameter(get("To"), "tag") != self.tag or not tag:
            return "481 Call/Transaction Does Not Exist"
        if get("Event").partition(";")[0].strip().lower() != "dialog":
            return "489 Bad Event"
        state = get("Subscription-State")
        if not cseq or state.partition(";")[0].strip().lower() not in {"active", "pending", "terminated"}:
            return "400 Bad Request"
        with self.notify_lock:
            if self.remote_tag and tag != self.remote_tag:
                return "481 Call/Transaction Does Not Exist"
            if int(cseq[1]) > self.notify_cseq:
                self.notify_cseq = int(cseq[1])
                self.remote_tag = tag
                self.notifications.put((state, body))
        return "200 OK"

    def status(self, timeout):
        state, body = self.notifications.get(timeout=timeout)
        kind = state.partition(";")[0].strip().lower()
        if kind == "terminated":
            reason = parameter(state, "reason").lower()
            if reason in {"noresource", "rejected"}:
                raise ValueError("BLF number not found." if reason == "noresource" else "BLF subscription rejected.")
            raise ValueError("BLF subscription ended.")
        if kind == "pending":
            return "Checking BLF…"
        try:
            return dialog_status(body, self.dialogs)
        except ElementTree.ParseError as exc:
            raise ValueError("Invalid BLF notification.") from exc

    def close(self):
        if self.remote_tag and not self.server.stop_event.is_set():
            with contextlib.suppress(OSError, ValueError):
                _, request = self.request(0)
                self.server.send_trunk_payload(self.state, self.route, request)
        if self.own_connection and self.state.get("conn") is not None:
            self.server.close_outbound_state_connection(self.state)


@functools.lru_cache(maxsize=16)
def tone_frames(ringtone, cadence=None):
    from endpoints import ENDPOINT_PCM_CHANNELS, ENDPOINT_PCM_FRAME_BYTES, ENDPOINT_PCM_SAMPLE_RATE

    pitch, warble_rate, on, off = TONES[ringtone]
    sample_rate = ENDPOINT_PCM_SAMPLE_RATE
    cadence = cadence or ((round(on * 1000), round(off * 1000)),)
    ramp = sample_rate * 0.005
    warble_period = round(sample_rate / warble_rate)
    low_step = math.tau * pitch * 0.84 / sample_rate
    high_step = math.tau * pitch * 1.16 / sample_rate
    audio = bytearray()
    for on_ms, off_ms in cadence:
        samples = on_ms * sample_rate // 1000
        phase = 0.0
        for i in range(samples):
            envelope = min(1, i / ramp, (samples - i - 1) / ramp)
            wave = math.sin(phase) + 0.18 * math.sin(2 * phase)
            audio.extend(struct.pack("<h", round(7000 * envelope * wave)) * ENDPOINT_PCM_CHANNELS)
            phase += low_step if i % warble_period < warble_period // 2 else high_step
        audio.extend(bytes(off_ms * sample_rate // 1000 * ENDPOINT_PCM_CHANNELS * 2))
    return tuple(bytes(audio[i:i + ENDPOINT_PCM_FRAME_BYTES]) for i in range(0, len(audio), ENDPOINT_PCM_FRAME_BYTES))


def ringtone_asset_path(ringtone):
    from srv.web.app import ASSET_DIR, asset_path

    name = ringtone.removeprefix("asset/")
    if not name or any(char in name for char in ("/", "\\", "\0")):
        raise ValueError("Invalid ringtone asset.")
    path = asset_path(name)
    if ASSET_DIR.resolve() not in path.parents or not path.is_file():
        raise FileNotFoundError(name)
    return path


def ringtone_frames(ringtone, cadence=None):
    if ringtone in TONES:
        yield from tone_frames(ringtone, cadence)
    elif ringtone.startswith("asset/"):
        from endpoints import endpoint_pcm_audio_frames

        path = ringtone_asset_path(ringtone)
        yield from endpoint_pcm_audio_frames("asset", resolve_file=lambda _: str(path))


def play(row, stop, cadence=None, deadline=None):
    from livepaged import LivePageSession

    try:
        if stop.is_set() or (deadline is not None and time.monotonic() >= deadline):
            return
        page = LivePageSession(None, None, row["destination"], sender=sender_name(row["name"]))
        page.broadcast_type = NAME
        page.broadcast_name = row["name"]
        page.skip_page_tones = True
        try:
            page.preflight()
            if stop.is_set() or (deadline is not None and time.monotonic() >= deadline):
                return
            page.enable_livepage_tracking()
            next_frame = time.monotonic()
            while page.control_sock is not None and not page.stop_event.is_set() and not stop.is_set():
                played = False
                with contextlib.closing(ringtone_frames(row["ringtone"], cadence)) as frames:
                    for frame in frames:
                        if (page.stop_event.is_set() or page.control_sock is None
                                or stop.wait(max(0, next_frame - time.monotonic()))):
                            return
                        if deadline is not None and time.monotonic() >= deadline:
                            return
                        page.forward_pcm_payload(frame)
                        played = True
                        next_frame = max(next_frame + 0.02, time.monotonic())
                if not played:
                    return
        finally:
            page.cleanup()
    except Exception:
        logger.exception("Night Ringer playback failed for endpoint %s", row["id"])


class RingPlayback:
    def __init__(self, row):
        self.remaining = row.get("ring_time_limit") or None
        self.stop = None
        self.started = None

    def pause(self, now):
        if self.stop is not None:
            self.stop.set()
            self.stop = None
            if self.remaining is not None:
                self.remaining = max(0, self.remaining - (now - self.started))

    def update(self, row, active, now, cadence=None, expires=None):
        if not active or (self.stop is not None and self.remaining is not None and now - self.started >= self.remaining):
            self.pause(now)
        if active and self.stop is None and self.remaining != 0:
            self.stop = threading.Event()
            self.started = now
            deadline = now + self.remaining if self.remaining is not None else None
            if expires is not None:
                deadline = expires if deadline is None else min(expires, deadline)
            threading.Thread(target=play, args=(row, self.stop, cadence, deadline), daemon=True).start()


class NightRingers:
    def __init__(self):
        self.subscriptions = {}
        self.monitors = {}
        self.extension_calls = {}
        self.probes = threading.BoundedSemaphore(4)

    def extension_key(self, server, headers, addr, transport):
        get = lambda name: server.get_first(headers, name) or ""
        branch = parameter(get("Via"), "branch")
        cseq = get("CSeq").split()
        return addr, transport, get("Call-ID"), get("From"), branch, cseq[0] if cseq else ""

    def extension_response(self, server, headers, addr, transport):
        key = self.extension_key(server, headers, addr, transport)
        with server.lock:
            call = self.extension_calls.get(key)
            return call["response"] if call else None

    def invite_extension(self, server, endpoint_id, headers, addr, transport, conn):
        from endpoints import sip_query_all

        key = self.extension_key(server, headers, addr, transport)
        if not key[4] or not re.fullmatch(r"[0-9]+", key[5]):
            return server.build_response(headers, "400 Bad Request")
        if parameter(server.get_first(headers, "To"), "tag"):
            return server.build_response(headers, "481 Call/Transaction Does Not Exist")
        rows = sip_query_all("SELECT * FROM night_ringers WHERE id=%s AND extension_route_id IS NOT NULL", (endpoint_id,))
        if not rows:
            return server.build_response(headers, "404 Not Found")
        row = rows[0]
        if row.get("disabled"):
            return server.build_response(headers, "480 Temporarily Unavailable")
        expires = str(server.get_first(headers, "Expires") or "").strip()
        timeout = int(expires) if re.fullmatch(r"[0-9]{1,10}", expires) else None
        if timeout == 0:
            return server.build_response(headers, "487 Request Terminated")
        tag = uuid.uuid4().hex[:12]
        ip, port = server.inbound_response_address(addr[0], transport=transport, conn=conn)
        response = server.build_response(headers, "180 Ringing", call_tag=tag, local_ip=ip, local_port=port, transport=transport)
        cadence = extension_cadence(", ".join(server.get_all(headers, "Alert-Info")), server.cisco_cucm_headers(headers))
        now = time.monotonic()
        call = dict(
            row=row, tag=tag, response=response, playback=RingPlayback(row), cadence=cadence,
            ended=False, deadline=now + timeout if timeout is not None else None,
            terminated=server.build_response(headers, "487 Request Terminated", call_tag=tag),
            remote_sip_ip=addr[0], remote_sip_port=addr[1], transport=transport, conn=conn,
        )
        with server.lock:
            existing = self.extension_calls.get(key)
            if existing:
                return existing["response"]
            self.extension_calls[key] = call
            self.sync_extension_ringing(call, datetime.now(), now)
        return response

    def sync_extension_ringing(self, call, local_time, now):
        row = call["row"]
        active = not row.get("disabled") and night_ringer_schedule.allows(night_ringer_schedule.load(row.get("active_schedule")), local_time)
        call["playback"].update(row, active, now, call["cadence"], call["deadline"])

    def end_extension(self, call, now):
        call["playback"].pause(now)
        call["ended"] = True
        call["response"] = call["terminated"]
        call["deadline"] = now + 32

    def cancel_extension(self, server, headers, addr, transport):
        key = self.extension_key(server, headers, addr, transport)
        with server.lock:
            call = self.extension_calls.get(key)
            if not call:
                return False
            if not call["ended"]:
                self.end_extension(call, time.monotonic())
        server.send_packet_to_call(call, server.build_response(headers, "200 OK", call_tag=call["tag"]))
        server.send_packet_to_call(call, call["terminated"])
        return True

    def update_extensions(self, server, configured):
        local_time = datetime.now()
        now = time.monotonic()
        finished = []
        with server.lock:
            for key, call in list(self.extension_calls.items()):
                if call["ended"]:
                    if call["deadline"] <= now:
                        del self.extension_calls[key]
                    continue
                previous = call["row"]
                row = previous if configured is None else configured.get(previous["id"])
                if call["deadline"] is not None and call["deadline"] <= now:
                    self.end_extension(call, now)
                    finished.append(call)
                elif (not row or row.get("extension_route_id") != previous.get("extension_route_id")
                      or row.get("number") != previous.get("number")):
                    call["playback"].pause(now)
                else:
                    call["row"] = row
                    self.sync_extension_ringing(call, local_time, now)
        for call in finished:
            server.send_packet_to_call(call, call["terminated"])

    @contextlib.contextmanager
    def subscribe(self, server, key):
        sub = Subscription(server, *key)
        self.subscriptions[sub.call_id] = sub
        try:
            yield sub
        finally:
            sub.close()
            self.subscriptions.pop(sub.call_id, None)

    def notify(self, server, headers, body, addr):
        sub = self.subscriptions.get(server.get_first(headers, "Call-ID"))
        if sub is not None:
            return server.build_response(headers, sub.notify(headers, body, addr))
        if (server.get_first(headers, "Event") or "").partition(";")[0].strip().lower() == "dialog":
            return server.build_response(headers, "481 Call/Transaction Does Not Exist")
        return server.build_response(headers, "501 Not Implemented")

    def probe(self, server, trunk_id, number):
        if not re.fullmatch(r"[0-9]{1,10}", trunk_id) or not NUMBER.fullmatch(number):
            raise ValueError("Choose a trunk and enter a valid BLF number.")
        key = (trunk_id, number)
        monitor = self.monitors.get(key)
        if monitor:
            if not monitor["ready"].wait(9):
                raise ValueError("No BLF status received.")
            if monitor["warning"]:
                raise ValueError(CUCM_BLF_WARNING if monitor.get("cucm_blf_rejected") else monitor["status"])
            return monitor["status"]
        if not self.probes.acquire(blocking=False):
            raise ValueError("BLF checks are busy. Try again.")
        try:
            with self.subscribe(server, key) as sub:
                sub.subscribe(30)
                deadline = time.monotonic() + 3
                try:
                    while True:
                        status = sub.status(max(0, deadline - time.monotonic()))
                        if status != "Checking BLF…":
                            return status
                        if time.monotonic() >= deadline:
                            raise queue.Empty
                except queue.Empty:
                    raise ValueError("No BLF status received.") from None
        except CucmBlfRejected as exc:
            raise ValueError(CUCM_BLF_WARNING) from exc
        finally:
            self.probes.release()

    def monitor(self, server, key, entry):
        stop = entry["stop"]
        schedules = [(row, night_ringer_schedule.load(row.get("active_schedule"))) for row in entry["rows"]]
        playback = {}
        while not stop.is_set() and not server.stop_event.is_set():
            try:
                with self.subscribe(server, key) as sub:
                    expires = sub.subscribe()
                    if not expires:
                        raise ValueError("BLF subscription ended.")
                    refresh = time.monotonic() + max(0.5, expires * 0.8)
                    first_status = time.monotonic() + 5
                    last_check = None
                    active_rows = set()
                    ringing_calls = set()
                    while not stop.is_set() and not server.stop_event.is_set():
                        now = time.monotonic()
                        if now >= refresh:
                            expires = sub.subscribe()
                            if not expires:
                                raise ValueError("BLF subscription ended.")
                            refresh = time.monotonic() + max(0.5, expires * 0.8)
                        try:
                            next_status = sub.status(0.25)
                        except queue.Empty:
                            if first_status and now >= first_status:
                                raise ValueError("No BLF status received.") from None
                        else:
                            if next_status != "Checking BLF…":
                                first_status = None
                                entry.update(status=next_status, warning=False)
                                entry["ready"].set()
                                calls, ringing_calls = dialog_call_ids(sub.dialogs)
                                for playback_key in list(playback):
                                    if playback_key[1] not in calls:
                                        playback.pop(playback_key).pause(time.monotonic())
                        local_minute = datetime.now().replace(second=0, microsecond=0)
                        check = (bool(ringing_calls), local_minute)
                        if check != last_check:
                            last_check = check
                            active_rows = {row["id"] for row, schedule in schedules
                                           if ringing_calls and night_ringer_schedule.allows(schedule, local_minute)}
                        now = time.monotonic()
                        for (row_id, call_id), ring in playback.items():
                            if row_id not in active_rows or call_id not in ringing_calls:
                                ring.pause(now)
                        for row, _ in schedules:
                            row_id = row["id"]
                            if row_id not in active_rows:
                                continue
                            for call_id in ringing_calls:
                                playback_key = (row_id, call_id)
                                if playback_key not in playback:
                                    playback[playback_key] = RingPlayback(row)
                                playback[playback_key].update(row, True, now)
                        entry["ringing"] = {row_id for (row_id, _), ring in playback.items() if ring.stop is not None}
            except (OSError, ValueError) as exc:
                entry.update(status=str(exc) if isinstance(exc, ValueError) else "Error getting BLF status.",
                             warning=True, cucm_blf_rejected=isinstance(exc, CucmBlfRejected))
                entry["ready"].set()
            except Exception:
                entry.update(status="Error getting BLF status.", warning=True, cucm_blf_rejected=False)
                entry["ready"].set()
                logger.exception("Night Ringer BLF monitor failed for trunk %s", key[0])
            finally:
                for ring in playback.values():
                    ring.pause(time.monotonic())
                entry["ringing"] = set()
            stop.wait(5)

    def run(self, server):
        try:
            while not server.stop_event.is_set():
                try:
                    configured = {}
                    endpoints_by_id = {row["id"]: row for row in rows()}
                    self.update_extensions(server, endpoints_by_id)
                    for row in endpoints_by_id.values():
                        if row.get("disabled") or row.get("extension_route_id"):
                            continue
                        key = (str(row["trunk_id"]), row["number"])
                        configured.setdefault(key, []).append(row)
                    for key, entry in list(self.monitors.items()):
                        if entry["rows"] != configured.get(key):
                            entry["stop"].set()
                        if not entry["thread"].is_alive():
                            self.monitors.pop(key, None)
                    for key, endpoints in configured.items():
                        if key in self.monitors:
                            continue
                        entry = dict(rows=endpoints, stop=threading.Event(), ready=threading.Event(),
                                     status="Checking BLF…", warning=False)
                        entry["thread"] = threading.Thread(target=self.monitor, args=(server, key, entry), daemon=True)
                        self.monitors[key] = entry
                        entry["thread"].start()
                except Exception:
                    logger.exception("Unable to load Night Ringer endpoints")
                    self.update_extensions(server, None)
                server.stop_event.wait(2)
        finally:
            for entry in self.monitors.values():
                entry["stop"].set()
            with server.lock:
                for call in self.extension_calls.values():
                    call["playback"].pause(time.monotonic())
                self.extension_calls.clear()
