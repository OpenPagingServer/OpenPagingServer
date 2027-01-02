import os
import sys
import os
import random
import socket
import ssl
import struct
import threading
import time
import uuid
import re
import urllib.parse
import importlib.util
import traceback
import base64
import hashlib
import select
import queue
import tempfile
import subprocess
import urllib.error
import urllib.request
import ipaddress
import json
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from srv import developer_log_message, print_developer_log

import pymysql
from dotenv import load_dotenv
from srv import freepbx
from sip.codec import SIP_CODEC_PAYLOADS, encode_sip_rtp_payload, normalize_sip_codec_name

try:
    import bcrypt
except:
    bcrypt = None

try:
    import dns.resolver
except Exception:
    dns = None

from sip import auth
from sip.audio_utils import EchoRTPSession, generate_wav, chain_generators, generate_supervision_beeps
from sip.rtp import RTPSession
from broadcasts import query_setting
from sip.tls_config import hostname_matches
from sip import blf, moh, night_ringer, provisioning, transparent, video, wakeup, routes as sip_routes
from srv.optional_features import CALL_RECORDING, feature_enabled, feature_override


def _auth_update_trunk_connection_by_user(username, connected_server, connected_transport, expires=None):
    fn = getattr(auth, "update_trunk_connection_by_user", None)
    if not callable(fn):
        return 0
    try:
        return fn(username, connected_server, connected_transport, expires)
    except Exception:
        return 0


def _auth_update_trunk_connection_by_ip(ipaddr, connected_server, connected_transport):
    fn = getattr(auth, "update_trunk_connection_by_ip", None)
    if not callable(fn):
        return 0
    try:
        return fn(ipaddr, connected_server, connected_transport)
    except Exception:
        return 0

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")
DEBUG = os.getenv("DEBUG", "").strip().lower() == "true"
OPENPAGINGSERVER_IPADDR_URL = "https://analytics.openpagingserver.org/ipaddr"
SIP_SECURITY_FALSE_VALUES = {"0", "false", "off", "disable", "disabled", "no"}
SIP_SCANNER_SIGNATURES = tuple(
    token.strip().lower()
    for token in (
        "friendly-scanner,sipvicious,sipv,sipcli,sip-scan,sipsak,sundayddr,iWar,CSipSimple,SIVuS,Gulp,"
        "smap,svmap,siparmyknife,friendly-request,Test Agent,VaxIPUserAgent,VaxSIPUserAgent,Mr.SIP,"
        "SIPVicious,Sippts,Nmap NSE,SIP Scanner,SIP Scanner v1.0,SIP Scanner v2.0,SIPVicious v1.0,"
        "SIPVicious v1.1,SIPVicious v1.2,Python SIP Scanner,SIP Auditor,SIP Enumerator,SIP Cracker,"
        "SVWAR,SVMAP,SVCRACK"
    ).split(",")
    if token.strip()
)
SIP_INTRUSION_ATTEMPT_LIMIT = 5
SIP_INTRUSION_WINDOW_SECONDS = 5 * 60
SIP_INTRUSION_BLOCK_SECONDS = 48 * 60 * 60
SIP_INTRUSION_STORAGE_PATH = "/var/spool/openpagingserver/.sipbannedips"
SIP_CODEC_DEFAULT_ORDER = ("G722", "OPUS", "PCMU", "PCMA", "G7221C", "G726-32")
SIP_CODEC_DEFAULT_ENABLED = {"PCMU", "G722"}
SIP_CODEC_LEGACY_DEFAULT_ORDER = ("PCMU", "G722", "PCMA", "OPUS")


def sip_abuse_override_enabled():
    return str(os.getenv("ALLOW_SIP_ABUSE", "") or "").strip().lower() == "true"

def sip_debug(message):
    message = developer_log_message(message)
    if DEBUG:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] DEBUG sip {message}", flush=True)


def certificate_hostnames(record):
    try:
        configured = json.loads(record.get("certbot_domains") or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        configured = []
    names = [str(value).strip().lower().rstrip(".") for value in configured if str(value).strip()]
    try:
        decoded = ssl._ssl._test_decode_cert(str(record.get("certificate_path") or ""))
    except (OSError, ValueError, ssl.SSLError):
        decoded = {}
    names.extend(
        str(value).strip().lower().rstrip(".")
        for kind, value in decoded.get("subjectAltName", ())
        if str(kind).lower() == "dns" and value
    )
    if not names:
        for rdn in decoded.get("subject", ()):
            for key, value in rdn:
                if key == "commonName" and value:
                    names.append(str(value).strip().lower().rstrip("."))
    return tuple(dict.fromkeys(name for name in names if name))


def create_ssl_context(certificates):
    contexts = []
    for record in certificates or []:
        candidate = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if hasattr(ssl, "TLSVersion") and hasattr(ssl.TLSVersion, "TLSv1_2"):
            candidate.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            candidate.load_cert_chain(
                certfile=str(record.get("certificate_path") or "").strip(),
                keyfile=str(record.get("private_key_path") or "").strip(),
            )
        except (OSError, ssl.SSLError):
            continue
        names = certificate_hostnames(record)
        if names:
            contexts.append((names, candidate))
    if not contexts:
        return None
    context = contexts[0][1]

    def select_context(sock, server_name, _initial_context):
        for names, candidate in contexts:
            if any(hostname_matches(name, server_name) for name in names):
                sock.context = candidate
                return None
        return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME

    context.set_servername_callback(select_context)
    return context


def parse_sip_codec_order_setting(value):
    requested = [normalize_sip_codec_name(token) for token in str(value or "").split(",")]
    requested = [token for token in requested if token]
    if tuple(requested) == SIP_CODEC_LEGACY_DEFAULT_ORDER:
        requested = list(SIP_CODEC_DEFAULT_ORDER)
    ordered = []
    seen = set()
    for token in requested:
        if token and token not in seen:
            ordered.append(token)
            seen.add(token)
    for token in SIP_CODEC_DEFAULT_ORDER:
        if token not in seen:
            ordered.append(token)
            seen.add(token)
    return ordered


def parse_sip_enabled_codecs_setting(value):
    raw = str(value or "").strip()
    if not raw:
        return set(SIP_CODEC_DEFAULT_ENABLED)
    enabled = {token for token in (normalize_sip_codec_name(part) for part in raw.split(",")) if token}
    return enabled or set(SIP_CODEC_DEFAULT_ENABLED)

def sip_sockname(sock):
    try:
        host, port = sock.getsockname()[:2]
        return f"{host}:{port}"
    except Exception:
        return "unknown"

loaded_triggers = {}
triggers_dir = os.path.join(os.path.dirname(__file__), "triggers")
if os.path.isdir(triggers_dir):
    for filename in os.listdir(triggers_dir):
        if filename.endswith(".py") and filename != "__init__.py":
            module_name = filename[:-3]
            filepath = os.path.join(triggers_dir, filename)
            spec = importlib.util.spec_from_file_location(module_name, filepath)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if hasattr(module, "trigger_name") and hasattr(module, "handle"):
                loaded_triggers[module.trigger_name] = module.handle

class SipCongestionError(Exception):
    pass


class SipOutboundRouteError(RuntimeError):
    pass


class PasscodeRTPSession(RTPSession):
    def __init__(self, target_ip, target_port, passcode, server, call_id, on_success=None, on_failure=None, on_finish=None, rtp_socket=None):
        super().__init__(target_ip, target_port, payload_generator=None, on_finish=on_finish, rtp_socket=rtp_socket)
        self.passcode = str(passcode).strip()
        self.video_leg = None
        self.server = server
        self.call_id = call_id
        self.on_success = on_success
        self.on_failure = on_failure
        self.last_digit_count = 0
        self._sequence = int(time.time() * 1000) & 0xFFFF
        self._timestamp = int(time.time() * 8000) & 0xFFFFFFFF
        self._ssrc = int(time.time() * 1000000) & 0xFFFFFFFF

    def stop(self):
        super().stop()
        if self.video_leg:
            self.video_leg.close()

    def _read_digits(self):
        try:
            return self.get_digits()
        except:
            return ""

    def _clear_digits_safe(self):
        try:
            self.clear_digits()
        except:
            pass
        self.last_digit_count = 0

    def _send_audio_frame(self, payload):
        encoded = self.encode_payload(payload)
        if not encoded:
            return
        packet = self.build_packet(self._sequence, self._timestamp, self._ssrc, encoded)
        self.socket.sendto(packet, (self.target_ip, self.target_port))
        self._sequence = (self._sequence + 1) & 0xFFFF
        self._timestamp = (self._timestamp + self.codec_info.get("samples_per_frame", 160)) & 0xFFFFFFFF

    def _prime_media_path(self, frames=6):
        try:
            frames = max(0, int(frames))
        except:
            frames = 0
        next_send = time.monotonic()
        for _ in range(frames):
            if self.stop_event.is_set():
                break
            try:
                self._send_audio_frame(b"\xff" * 160)
            except:
                break
            next_send += 0.02
            while not self.stop_event.is_set():
                wait = next_send - time.monotonic()
                if wait <= 0:
                    break
                try:
                    r, _, _ = select.select([self.socket], [], [], min(wait, 0.02))
                    if r:
                        data, addr = self.socket.recvfrom(4096)
                        self._learn_packet_source(addr, data)
                        pt, payload = self._parse_rtp(data)
                        if pt is not None:
                            self._handle_dtmf(pt, payload)
                except:
                    break

    def _code_ok(self, value):
        value = str(value)
        stored = str(self.passcode).strip()
        if not stored:
            return True
        if stored.startswith("pbkdf2:"):
            from werkzeug.security import check_password_hash
            return check_password_hash(stored, value)
        if stored.lower().startswith("bcrypt"):
            if bcrypt is None:
                return False
            hashed = stored[6:].strip()
            if hashed.startswith(":"):
                hashed = hashed[1:].strip()
            try:
                return bcrypt.checkpw(value.encode("utf-8"), hashed.encode("utf-8"))
            except:
                return False
        return value == stored

    def _send_prompt(self, gen, interruptible=True):
        next_send = time.monotonic()
        for payload in gen:
            if self.stop_event.is_set():
                break
            digits = self._read_digits()
            if interruptible and len(digits) > self.last_digit_count:
                self.last_digit_count = len(digits)
                break
            try:
                self._send_audio_frame(payload)
            except:
                break
            next_send += 0.02
            while not self.stop_event.is_set():
                now = time.monotonic()
                wait = next_send - now
                if wait <= 0:
                    break
                try:
                    r, _, _ = select.select([self.socket], [], [], min(wait, 0.02))
                    if r:
                        data, addr = self.socket.recvfrom(4096)
                        self._learn_packet_source(addr, data)
                        pt, rtp_payload = self._parse_rtp(data)
                        if pt is not None:
                            self._handle_dtmf(pt, rtp_payload)
                            digits = self._read_digits()
                            if interruptible and len(digits) > self.last_digit_count:
                                self.last_digit_count = len(digits)
                                return
                except:
                    break

    def _wait_for_code(self, digit_count=None):
        wait_started = time.time()
        first_digit_time = None
        last_digit_time = None
        while not self.stop_event.is_set():
            digits = self._read_digits()
            if digits:
                if first_digit_time is None:
                    first_digit_time = time.time()
                last_digit_time = time.time()
                self.last_digit_count = len(digits)
                if "#" in digits:
                    return digits.split("#", 1)[0]
                if digit_count is not None and len(digits) >= digit_count:
                    return digits[:digit_count]
            if digit_count is not None and time.time() - wait_started >= 30:
                return None
            if first_digit_time is not None and time.time() - last_digit_time >= 30:
                return digits
            if first_digit_time is None and time.time() - wait_started >= 30:
                return None
            try:
                r, _, _ = select.select([self.socket], [], [], 0.05)
                if r:
                    data, addr = self.socket.recvfrom(4096)
                    self._learn_packet_source(addr, data)
                    pt, payload = self._parse_rtp(data)
                    if pt is not None:
                        self._handle_dtmf(pt, payload)
            except:
                break
        return None

    def _run_trigger_audio(self):
        next_send = time.monotonic()
        while not self.stop_event.is_set():
            gen = self.payload_generator
            if gen is None:
                time.sleep(0.05)
                continue
            try:
                payload = next(gen)
            except StopIteration:
                break
            packet = self.build_packet(self._sequence, self._timestamp, self._ssrc, payload)
            try:
                self.socket.sendto(packet, (self.target_ip, self.target_port))
            except:
                break
            self._sequence = (self._sequence + 1) & 0xFFFF
            self._timestamp = (self._timestamp + 160) & 0xFFFFFFFF
            next_send += 0.02
            sleep_for = next_send - time.monotonic()
            if sleep_for > 0:
                try:
                    r, _, _ = select.select([self.socket], [], [], sleep_for)
                    if r:
                        data, addr = self.socket.recvfrom(4096)
                        self._learn_packet_source(addr, data)
                        pt, payload = self._parse_rtp(data)
                        if pt is not None:
                            self._handle_dtmf(pt, payload)
                except:
                    pass

    def run(self):
        ok = not self.passcode
        try:
            self._prime_media_path(getattr(self, "initial_silence_frames", 6) or 6)
            self.initial_silence_frames = 0
            for attempt in range(3 if self.passcode else 0):
                if self.stop_event.is_set():
                    break
                self._clear_digits_safe()
                self._send_prompt(generate_wav("./audio/enter-password.wav"), interruptible=True)
                entered = self._wait_for_code()
                if entered is None:
                    break
                if self._code_ok(entered):
                    ok = True
                    break
                if attempt < 2:
                    self._clear_digits_safe()
                    self._send_prompt(generate_wav("./audio/bad-password-reenter.wav"), interruptible=True)
            if ok:
                if self.on_success:
                    self.on_success(self)
                else:
                    self._run_trigger_audio()
            else:
                self._clear_digits_safe()
                self._send_prompt(generate_wav("./audio/bad-password-goodbye.wav"), interruptible=False)
                if self.on_failure:
                    self.on_failure()
        finally:
            try:
                self.socket.close()
            except:
                pass
            if self.on_finish is not None and not self.stop_event.is_set():
                try:
                    self.on_finish()
                except:
                    pass


class WakeupRTPSession(PasscodeRTPSession):
    def __init__(self, *args, trunk, caller, **kwargs):
        super().__init__(*args, **kwargs)
        self.trunk = trunk
        self.caller = caller
        self.on_answer = None

    def _ask(self, name, digits=1):
        self._clear_digits_safe()
        self._send_prompt(wakeup.prompt(name))
        return self._wait_for_code(digits)

    def _say(self, name, when=None):
        audio = wakeup.prompt(name)
        if when is not None:
            audio = chain_generators(audio, wakeup.speak_time(when))
        self._send_prompt(audio, interruptible=False)

    def _schedule_call(self, connect):
        clock = self._ask("choose-format")
        if clock not in ("1", "2"):
            return clock is not None

        digits = self._ask("enter-time-12" if clock == "1" else "enter-time-24", 4)
        if digits is None:
            return False
        period = None
        if clock == "1":
            choice = self._ask("choose-period")
            if choice not in ("1", "2"):
                return choice is not None
            period = "am" if choice == "1" else "pm"

        if not wakeup.enabled(connect) or not wakeup.valid_route(connect, self.trunk):
            self._say("unavailable")
            return False
        try:
            when = wakeup.next_call_time(digits, period=period)
            wakeup.schedule(connect, self.trunk, self.caller, when)
        except ValueError:
            self._say("invalid-time")
        else:
            self._say("scheduled", when)
        return True

    def _list_calls(self, connect):
        upcoming = wakeup.caller_schedule(connect, self.trunk, self.caller)
        if not upcoming:
            self._say("none")
            return True
        for call_id, when in upcoming:
            if self.stop_event.is_set():
                return False
            self._say("listed", when)
            while not self.stop_event.is_set():
                choice = self._ask("list-options")
                if choice is None:
                    return False
                if choice == "3":
                    return True
                if choice == "1":
                    break
                if choice != "2":
                    continue
                confirm = self._ask("confirm-delete")
                if confirm is None:
                    return False
                if confirm == "1":
                    deleted = wakeup.delete_pending(connect, call_id, caller=(self.trunk, self.caller))
                    self._say("deleted" if deleted else "missing")
                    break
        self._say("end-of-list")
        return True

    def _run_trigger_audio(self):
        connect = self.server.connect_db
        try:
            if not self.trunk or not wakeup.enabled(connect) or not wakeup.valid_destination(self.caller):
                self._say("unavailable")
                return
            wakeup.ensure_schema(connect)
            if self.on_answer and not self.stop_event.is_set():
                self._send_prompt(self.on_answer(), interruptible=False)
            while not self.stop_event.is_set():
                choice = self._ask("menu")
                if choice is None or self.stop_event.is_set():
                    return
                if choice == "1" and not self._schedule_call(connect):
                    return
                if choice == "2" and not self._list_calls(connect):
                    return
        except Exception:
            self._say("unavailable")


def safe_int(value, default):
    try:
        return int(str(value).strip())
    except Exception:
        return default


def safe_float(value, default):
    try:
        return float(str(value).strip())
    except Exception:
        return default


def truthy_setting(value, default=False):
    if value in (None, ""):
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def clean_nat_mode(value, default="auto"):
    token = str(value if value is not None else "").strip().lower()
    if token in {"auto", "automatic", ""}:
        return "auto"
    if token in {"yes", "force", "forced", "always"}:
        return "yes"
    if token in {"no", "off", "disable", "disabled", "0", "false"}:
        return "no"
    if token in {"1", "true", "on", "enable", "enabled"}:
        return "auto"
    return default


OUTBOUND_TRUNK_REGISTER_INTERVAL = 30
OUTBOUND_TRUNK_AUTH_RETRY_STEP = 300
OUTBOUND_TRUNK_AUTH_RETRY_MAX = 3600
SIP_RTP_DEFAULT_PORT_START = 40000
SIP_RTP_DEFAULT_PORT_END = 50000

SIP_COMPACT_HEADERS = {
    "call-id": "i",
    "contact": "m",
    "content-encoding": "e",
    "content-length": "l",
    "content-type": "c",
    "event": "o",
    "from": "f",
    "refer-to": "r",
    "referred-by": "b",
    "subject": "s",
    "supported": "k",
    "to": "t",
    "via": "v",
}


def sip_header_lookup_names(name):
    lowered = str(name or "").strip().lower()
    names = {lowered}
    for full, compact in SIP_COMPACT_HEADERS.items():
        if lowered in {full, compact}:
            names.add(full)
            names.add(compact)
            break
    return names


def sip_bytes(raw):
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, bytearray):
        return bytes(raw)
    return str(raw or "").encode("utf-8", errors="ignore")


def sip_header_end(data):
    best = None
    best_sep_len = 0
    for sep in (b"\r\n\r\n", b"\n\n", b"\r\r"):
        idx = data.find(sep)
        if idx != -1 and (best is None or idx < best):
            best = idx
            best_sep_len = len(sep)
    if best is None:
        return -1, 0
    return best, best_sep_len


def sip_header_lines(head):
    text = head.decode("utf-8", errors="ignore") if isinstance(head, bytes) else str(head or "")
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def sip_header_tuples_from_lines(lines):
    headers = []
    for line in lines[1:]:
        if not line:
            continue
        if line[:1] in " \t" and headers:
            name, value = headers[-1]
            headers[-1] = (name, value + " " + line.strip())
            continue
        if ":" in line:
            name, value = line.split(":", 1)
            headers.append((name.strip(), value.strip()))
    return headers


def sip_content_length(value):
    match = re.search(r"\d+", str(value or ""))
    return int(match.group(0)) if match else 0


def sip_head_content_length(head):
    found = False
    content_length = 0
    for name, value in sip_header_tuples_from_lines(sip_header_lines(head)):
        if name.strip().lower() in sip_header_lookup_names("Content-Length"):
            found = True
            content_length = sip_content_length(value)
            break
    return found, content_length


def sip_split_message(raw):
    data = sip_bytes(raw)
    header_end, sep_len = sip_header_end(data)
    if header_end == -1:
        return data, b""
    return data[:header_end], data[header_end + sep_len:]


def sip_latchable_rtp_packet(packet):
    if len(packet) < 12:
        return False
    if ((packet[:1] or b"\x00")[0] >> 6) != 2:
        return False
    packet_type = packet[1] if len(packet) > 1 else 0
    return not (192 <= packet_type <= 223)


def parse_authenticate_header(value):
    raw = str(value or "").strip()
    if not raw:
        return "", {}
    scheme, _, rest = raw.partition(" ")
    pairs = {}
    for match in re.finditer(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,]+))', rest):
        pairs[match.group(1).lower()] = match.group(2) if match.group(2) is not None else match.group(3).strip()
    return scheme.strip(), pairs


def digest_response(username, password, realm, nonce, method, uri, qop=None, nc=None, cnonce=None):
    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
    if qop:
        return hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode("utf-8")).hexdigest()
    return hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()


class SipClientTransaction:
    def __init__(self):
        self.responses = queue.Queue()

    def put(self, item):
        self.responses.put(item)

    def get(self, timeout=None):
        return self.responses.get(timeout=timeout)


class OutboundSipCall:
    def __init__(self, server, call_id, trunk_id, number, transport, rtp_socket, local_media_ip, advertised_media_ip, advertised_media_port, local_sip_ip, local_sip_port):
        self.server = server
        self.call_id = call_id
        self.trunk_id = trunk_id
        self.number = number
        self.transport = transport
        self.rtp_socket = rtp_socket
        self.local_media_ip = local_media_ip
        self.advertised_media_ip = advertised_media_ip
        self.advertised_media_port = safe_int(advertised_media_port, rtp_socket.getsockname()[1])
        self.local_sip_ip = local_sip_ip
        self.local_sip_port = local_sip_port
        self.local_rtp_port = rtp_socket.getsockname()[1]
        self.remote_media_ip = ""
        self.remote_media_port = 0
        self.remote_sip_ip = ""
        self.remote_sip_port = 0
        self.remote_contact = ""
        self.record_routes = []
        self.from_h = ""
        self.to_h = ""
        self.request_uri = ""
        self.conn = None
        self.cseq = 1
        self.local_tag = uuid.uuid4().hex[:10]
        self.answered = False
        self.failed = False
        self.failure_reason = ""
        self.answered_event = threading.Event()
        self.replay_requested = threading.Event()
        self.replay_deadline = 0
        self.replay_rtp_event = None
        self.replay_info_cseq = -1
        self.telephone_event_payload = None
        self.finished_event = threading.Event()
        self.disconnected_event = threading.Event()
        self.lock = threading.Lock()
        self.released = False
        self.media_path_primed = False
        self.acked_invite_cseqs = set()
        self.pracked_rseqs = set()
        self.invite_route = {}
        self.invite_state = None
        self.invite_route_headers = []
        self.invite_to_h = ""
        self.invite_provisional = False
        self.invite_cancel_sent = False
        self.hangup_reason = ""
        self.next_local_cseq = 2
        self.rtp_sequence = random.randrange(0, 65536)
        self.rtp_timestamp = random.randrange(0, 4294967296)
        self.rtp_ssrc = random.randrange(0, 4294967296)
        self.rtp_packets_sent = 0
        self.rtp_packets_received = 0
        self.negotiated_codec = "PCMU"
        self.negotiated_payload_type = 0
        self.rtp_encoder = None
        self.rtp_encoder_codec = ""

    def note_replay_digit(self):
        if time.monotonic() < self.replay_deadline:
            self.replay_requested.set()

    def set_telephone_event_payload(self, sdp):
        audio = re.search(r"(?im)^m=audio [^\r\n]+[\s\S]*?(?=^m=|\Z)", sdp)
        match = re.search(r"(?im)^a=rtpmap:(\d+) telephone-event/8000\s*$", audio[0]) if audio else None
        self.telephone_event_payload = int(match[1]) if match else None

    def wait_answer(self, timeout=None):
        return self.answered_event.wait(timeout)

    def mark_answered(self):
        self.answered = True
        self.answered_event.set()

    def mark_failed(self, reason):
        self.failed = True
        self.failure_reason = str(reason or "")
        self.finished_event.set()
        self.answered_event.set()

    def mark_disconnected(self):
        self.disconnected_event.set()
        self.finished_event.set()

    def hangup(self, reason_text=""):
        reason_text = str(reason_text or "").strip()
        if reason_text:
            self.hangup_reason = reason_text
        self.server.finish_outbound_call(self.call_id)

class SipServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.outbound_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.udp_sock = None
        self.tcp_sock = None
        self.tls_sock = None
        self.active_port = None
        self.active_tls_port = None
        self.tls_configuration = None
        self.enabled = None
        self.manager_thread = None
        self.pinger_thread = None
        self.wakeup_thread = None
        self.calls = {}
        self.pending_transparent_calls = {}
        self.transparent_broadcast_attempts = {}
        self.pending_pings = {}
        self.registrations = {}
        self.registration_peers = {}
        self.line_keys = blf.LineKeys()
        self.blf_thread = None
        self.night_ringers = night_ringer.NightRingers()
        self.night_ringer_thread = None
        self.client_transactions = {}
        self.outbound_calls = {}
        self.outbound_trunks = {}
        self.tcp_buffers = {}
        self.rtp_port_cursor = None
        self.public_ip_cache = {"value": "", "loaded_at": 0.0}
        self.intrusion_trunk_networks = ()
        self.intrusion_outbound_ips = frozenset()
        self.intrusion_servers = ()
        self.intrusion_dns_refresh = 0.0
        self.sip_intrusion_attempts = {}
        self.sip_intrusion_blocks = {}
        self.sip_intrusion_storage_path = SIP_INTRUSION_STORAGE_PATH
        self.sip_intrusion_storage_mtime = 0.0
        self.load_sip_intrusion_storage(force=True)

    def connect_db(self):
        return pymysql.connect(
            host=DB_HOST,
            user=DB_USER,
            password=DB_PASS,
            database=DB_NAME,
            autocommit=True,
        )

    def table_columns(self, table):
        conn = self.connect_db()
        try:
            with conn.cursor() as cur:
                cur.execute(f"SHOW COLUMNS FROM `{table}`")
                return {str(row[0] or "") for row in cur.fetchall() if row and row[0]}
        finally:
            conn.close()

    def sip_trunk_select_columns(self):
        existing = self.table_columns("sip-trunks")
        defaults = {
            "speaker_delay": "NULL",
            "device_kind": "NULL",
            "direct_media": "0",
            "id": "0",
            "name": "''",
            "auth": "''",
            "trunk_type": "''",
            "username": "''",
            "password": "''",
            "ipaddr": "'0.0.0.0'",
            "status": "'Offline'",
            "callerid_number": "''",
            "callerid_name": "''",
            "servers_json": "''",
            "outbound_nat": "'auto'",
            "connected_server": "''",
            "connected_transport": "''",
        }
        columns = []
        for name, default_sql in defaults.items():
            if name in existing:
                columns.append(f"`{name}`")
            else:
                columns.append(f"{default_sql} AS `{name}`")
        return ", ".join(columns)

    def read_setting(self, key):
        candidates = [
            ("parameter", "value"),
            ("parameters", "value"),
            ("name", "value"),
            ("setting", "value"),
            ("key", "value"),
            ("parameter", "setting_value"),
            ("parameters", "setting_value"),
            ("name", "setting_value"),
            ("setting", "setting_value"),
            ("key", "setting_value"),
        ]
        conn = self.connect_db()
        try:
            with conn.cursor() as cur:
                for key_col, value_col in candidates:
                    try:
                        cur.execute(
                            f"SELECT `{value_col}` FROM `systemsettings` WHERE `{key_col}` = %s LIMIT 1",
                            (key,),
                        )
                        row = cur.fetchone()
                        if row is not None:
                            return row[0]
                    except pymysql.MySQLError:
                        continue
        finally:
            conn.close()
        return None

    def get_settings(self):
        enabled_raw = self.read_setting("enable_insecure_sip")
        port_raw = self.read_setting("insecure_sip_port")
        try:
            enabled = int(enabled_raw) == 1
        except:
            enabled = False
        try:
            port = int(port_raw)
        except:
            port = 5060
        if port < 1 or port > 65535:
            port = 5060
        return enabled, port

    def get_tls_settings(self):
        enabled_raw = self.read_setting("enable_secure_sip")
        port_raw = self.read_setting("secure_sip_port")
        try:
            enabled = int(enabled_raw) == 1
        except (TypeError, ValueError):
            enabled = False
        try:
            port = int(port_raw)
        except (TypeError, ValueError):
            port = 5061
        if port < 1 or port > 65535:
            port = 5061
        return enabled, port, self.tls_certificates() if enabled else []

    def tls_certificates(self):
        conn = self.connect_db()
        try:
            with conn.cursor() as cur:
                try:
                    cur.execute("SELECT certificate_path, private_key_path, certbot_domains FROM certificates")
                except pymysql.MySQLError:
                    return []
                return [
                    {
                        "certificate_path": row[0],
                        "private_key_path": row[1],
                        "certbot_domains": row[2],
                    }
                    for row in cur.fetchall()
                ]
        finally:
            conn.close()

    def sip_security_setting_enabled(self, key, default=True):
        if not sip_abuse_override_enabled():
            return True
        raw = self.read_setting(key)
        token = str(raw if raw is not None else "").strip().lower()
        if not token:
            return bool(default)
        return token not in SIP_SECURITY_FALSE_VALUES

    def scanner_blocking_enabled(self):
        return self.sip_security_setting_enabled("sip_block_scanners", default=True)

    def intrusion_prevention_enabled(self):
        return self.sip_security_setting_enabled("sip_intrusion_prevention", default=True)

    def drop_transport_connection(self, conn):
        if conn is None:
            return
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    def scanner_header_matches(self, headers):
        candidates = []
        for header_name in ("User-Agent", "Server"):
            value = self.get_first(headers, header_name)
            if value:
                candidates.append(str(value).strip().lower())
        for value in candidates:
            for signature in SIP_SCANNER_SIGNATURES:
                if signature in value:
                    return True
        return False

    def valid_sip_intrusion_ip(self, value):
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            return str(ipaddress.ip_address(text))
        except Exception:
            return ""

    def load_sip_intrusion_storage(self, force=False):
        path = Path(self.sip_intrusion_storage_path)
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            mtime = 0.0
        except Exception:
            return False
        if not force and mtime == self.sip_intrusion_storage_mtime:
            return False
        now = time.time()
        blocks = {}
        attempts = {}
        if mtime > 0:
            try:
                for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    parts = raw_line.strip().split()
                    if not parts:
                        continue
                    kind = parts[0].lower()
                    if kind == "block" and len(parts) >= 3:
                        ip_text = self.valid_sip_intrusion_ip(parts[1])
                        if not ip_text:
                            continue
                        blocked_until = safe_float(parts[2], 0.0)
                        if blocked_until > now:
                            blocks[ip_text] = blocked_until
                    elif kind == "attempt" and len(parts) >= 3:
                        ip_text = self.valid_sip_intrusion_ip(parts[1])
                        if not ip_text:
                            continue
                        stamps = [safe_float(item, 0.0) for item in parts[2:]]
                        stamps = [stamp for stamp in stamps if stamp >= now - SIP_INTRUSION_WINDOW_SECONDS and stamp <= now + 60]
                        if stamps:
                            attempts[ip_text] = stamps
                    elif len(parts) >= 1:
                        ip_text = self.valid_sip_intrusion_ip(parts[0])
                        if ip_text:
                            blocks[ip_text] = now + SIP_INTRUSION_BLOCK_SECONDS
            except Exception:
                return False
        with self.lock:
            self.sip_intrusion_blocks = blocks
            self.sip_intrusion_attempts = attempts
            self.sip_intrusion_storage_mtime = mtime
        return True

    def save_sip_intrusion_storage(self):
        path = Path(self.sip_intrusion_storage_path)
        now = time.time()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = []
            with self.lock:
                blocks = dict(self.sip_intrusion_blocks)
                attempts = {key: list(value) for key, value in self.sip_intrusion_attempts.items()}
            for ip_text in sorted(blocks):
                blocked_until = safe_float(blocks.get(ip_text), 0.0)
                if blocked_until > now:
                    lines.append(f"block {ip_text} {blocked_until:.3f}")
            cutoff = now - SIP_INTRUSION_WINDOW_SECONDS
            for ip_text in sorted(attempts):
                stamps = [safe_float(item, 0.0) for item in attempts.get(ip_text, []) if safe_float(item, 0.0) >= cutoff]
                if stamps:
                    lines.append("attempt " + ip_text + " " + " ".join(f"{stamp:.3f}" for stamp in stamps))
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
            os.replace(temporary, path)
            try:
                self.sip_intrusion_storage_mtime = path.stat().st_mtime
            except Exception:
                pass
            return True
        except Exception:
            return False

    def sip_intrusion_cleanup(self, now=None):
        current = float(time.time() if now is None else now)
        cutoff = current - SIP_INTRUSION_WINDOW_SECONDS
        changed = False
        with self.lock:
            for ip_text, blocked_until in list(self.sip_intrusion_blocks.items()):
                if safe_float(blocked_until, 0.0) <= current:
                    self.sip_intrusion_blocks.pop(ip_text, None)
                    changed = True
            for ip_text, stamps in list(self.sip_intrusion_attempts.items()):
                kept = [stamp for stamp in stamps if safe_float(stamp, 0.0) >= cutoff]
                if kept:
                    if kept != stamps:
                        self.sip_intrusion_attempts[ip_text] = kept
                        changed = True
                else:
                    self.sip_intrusion_attempts.pop(ip_text, None)
                    changed = True
        if changed:
            self.save_sip_intrusion_storage()
        return changed

    def refresh_intrusion_trunks(self):
        with self.connect_db() as conn, conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute("SELECT auth, trunk_type, ipaddr, servers_json FROM `sip-trunks` "
                        "WHERE auth IN ('IP','OUTBOUND') OR trunk_type='OUTBOUND_AUTH' "
                        "OR COALESCE(servers_json,'')<>'' ORDER BY id")
            rows = cur.fetchall()
        networks = set()
        servers = []
        for row in rows:
            if self.is_outbound_trunk_row(row):
                for item in self.parse_servers_json(row.get("servers_json"))[:8]:
                    server = self.clean_trunk_server(item)
                    if server:
                        servers.append(server)
            elif str(row.get("auth")).upper() == "IP":
                try:
                    network = ipaddress.ip_network(str(row.get("ipaddr") or "").strip(), strict=False)
                except ValueError:
                    continue
                if network.prefixlen and not (network.num_addresses == 1 and network.network_address.is_unspecified):
                    networks.add(network)
        self.intrusion_trunk_networks = tuple(networks)
        now = time.monotonic()
        if servers == self.intrusion_servers and now < self.intrusion_dns_refresh:
            return
        hosts = set()
        for server in servers:
            hosts.update((server["server"], server["outbound_proxy"]))
            hosts.update(route["host"] for route in self.resolve_trunk_server_routes(server))
        addresses = set()
        for host in hosts:
            if not host:
                continue
            literal = self.valid_sip_intrusion_ip(host)
            addresses.update({literal} if literal else self.resolve_host_ips(host))
        self.intrusion_outbound_ips = frozenset(addresses - {"0.0.0.0", "::"})
        self.intrusion_servers = servers
        self.intrusion_dns_refresh = now + 60

    def intrusion_exempt_locked(self, ip_text, now):
        if ip_text in self.intrusion_outbound_ips:
            return True
        try:
            address = ipaddress.ip_address(ip_text)
        except ValueError:
            return False
        if any(address in network for network in self.intrusion_trunk_networks):
            return True
        return any(route["host"] == ip_text and self.registrations.get(user, 0) > now
                   for user, (route, _) in self.registration_peers.items())

    def intrusion_ip_blocked(self, ipaddr, now=None):
        if not self.intrusion_prevention_enabled():
            return False
        self.load_sip_intrusion_storage()
        current = float(time.time() if now is None else now)
        ip_text = self.valid_sip_intrusion_ip(ipaddr) or str(ipaddr or "").strip()
        expired = False
        with self.lock:
            blocked_until = float(self.sip_intrusion_blocks.get(ip_text, 0) or 0)
            if blocked_until > current:
                return not self.intrusion_exempt_locked(ip_text, current)
            if ip_text in self.sip_intrusion_blocks:
                self.sip_intrusion_blocks.pop(ip_text, None)
                expired = True
        if expired:
            self.save_sip_intrusion_storage()
        return False

    def note_unauthorized_attempt(self, ipaddr, method, conn=None):
        if str(method or "").strip().upper() not in {"REGISTER", "INVITE"}:
            return False
        if not self.intrusion_prevention_enabled():
            return False
        self.load_sip_intrusion_storage()
        ip_text = self.valid_sip_intrusion_ip(ipaddr) or str(ipaddr or "").strip()
        now = time.time()
        save_needed = False
        with self.lock:
            if self.intrusion_exempt_locked(ip_text, now):
                return False
            blocked_until = float(self.sip_intrusion_blocks.get(ip_text, 0) or 0)
            if blocked_until > now:
                blocked = True
            else:
                cutoff = now - SIP_INTRUSION_WINDOW_SECONDS
                attempts = [stamp for stamp in self.sip_intrusion_attempts.get(ip_text, []) if stamp >= cutoff]
                attempts.append(now)
                if len(attempts) >= SIP_INTRUSION_ATTEMPT_LIMIT:
                    self.sip_intrusion_blocks[ip_text] = now + SIP_INTRUSION_BLOCK_SECONDS
                    self.sip_intrusion_attempts.pop(ip_text, None)
                    blocked = True
                else:
                    self.sip_intrusion_attempts[ip_text] = attempts
                    blocked = False
                save_needed = True
        if save_needed:
            self.save_sip_intrusion_storage()
        if blocked:
            self.drop_transport_connection(conn)
        return blocked

    def should_drop_silently(self, headers, ipaddr, conn=None):
        if self.scanner_blocking_enabled() and self.scanner_header_matches(headers):
            self.drop_transport_connection(conn)
            return True
        if self.intrusion_ip_blocked(ipaddr):
            self.drop_transport_connection(conn)
            return True
        return False

    def sip_nat_enabled(self):
        return self.sip_nat_mode() != "no"

    def sip_nat_mode(self):
        return clean_nat_mode(self.read_setting("sip_nat_support"), "auto")

    def effective_nat_mode(self, nat_mode=None):
        mode = clean_nat_mode(nat_mode if nat_mode is not None else self.sip_nat_mode(), "auto")
        if nat_mode is not None and mode == "auto":
            global_mode = self.sip_nat_mode()
            if global_mode in {"yes", "no"}:
                return global_mode
        return mode

    def sip_external_ipv4_mode(self):
        mode = str(self.read_setting("sip_external_ipv4_mode") or "auto").strip().lower()
        return mode if mode in {"auto", "manual"} else "auto"

    def sip_manual_external_ipv4(self):
        value = str(self.read_setting("sip_external_ipv4") or "").strip()
        try:
            ipaddress.IPv4Address(value)
            return value
        except Exception:
            return ""

    def ensure_sip_rtp_port_range_settings(self):
        defaults = [
            ("sip_rtp_port_start", str(SIP_RTP_DEFAULT_PORT_START), "SIP RTP port range start"),
            ("sip_rtp_port_end", str(SIP_RTP_DEFAULT_PORT_END), "SIP RTP port range end"),
        ]
        conn = self.connect_db()
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO systemsettings (`parameter`, `value`, `description`)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        `value` = IF(TRIM(COALESCE(`value`, '')) = '', VALUES(`value`), `value`),
                        `description` = VALUES(`description`)
                    """,
                    defaults,
                )
        finally:
            conn.close()

    def sip_rtp_port_range(self):
        start_raw = self.read_setting("sip_rtp_port_start")
        end_raw = self.read_setting("sip_rtp_port_end")
        if start_raw in (None, "") or end_raw in (None, ""):
            self.ensure_sip_rtp_port_range_settings()
            if start_raw in (None, ""):
                start_raw = SIP_RTP_DEFAULT_PORT_START
            if end_raw in (None, ""):
                end_raw = SIP_RTP_DEFAULT_PORT_END
        start = safe_int(start_raw, SIP_RTP_DEFAULT_PORT_START)
        end = safe_int(end_raw, SIP_RTP_DEFAULT_PORT_END)
        if start < 1024:
            start = 1024
        if end > 65535:
            end = 65535
        if start > end:
            start, end = end, start
        if start % 2:
            start += 1
        if end % 2:
            end -= 1
        return start, end

    def sip_external_ipv4(self, force=False):
        if not force and self.sip_nat_mode() == "no":
            return ""
        if self.sip_external_ipv4_mode() == "manual":
            return self.sip_manual_external_ipv4()
        now = time.time()
        cached_value = str(self.public_ip_cache.get("value") or "").strip()
        cached_at = float(self.public_ip_cache.get("loaded_at") or 0.0)
        if cached_value and not force and (now - cached_at) < 300:
            return cached_value
        try:
            request_obj = urllib.request.Request(OPENPAGINGSERVER_IPADDR_URL, headers={"User-Agent": "OpenPagingServer"})
            with urllib.request.urlopen(request_obj, timeout=3) as response:
                payload = response.read().decode("utf-8", errors="ignore").strip()
            ipaddress.IPv4Address(payload)
            self.public_ip_cache = {"value": payload, "loaded_at": now}
            return payload
        except Exception:
            if cached_value:
                return cached_value
            return ""

    def is_private_address(self, value):
        try:
            return ipaddress.ip_address(str(value or "").strip()).is_private
        except Exception:
            return False

    def normalize_sdp_media_ip(self, media_ip, fallback_ip="", nat_mode=None):
        candidate = str(media_ip or "").strip()
        fallback = str(fallback_ip or "").strip()
        if not candidate:
            return fallback
        try:
            candidate_ip = ipaddress.ip_address(candidate)
        except Exception:
            return candidate
        if (
            candidate_ip.is_unspecified
            or candidate_ip.is_loopback
            or candidate_ip.is_multicast
            or candidate_ip.is_link_local
        ):
            return fallback or candidate
        if fallback:
            try:
                fallback_ipaddr = ipaddress.ip_address(fallback)
            except Exception:
                fallback_ipaddr = None
            if (
                self.effective_nat_mode(nat_mode) != "no"
                and fallback_ipaddr is not None
                and candidate_ip.is_private
                and not fallback_ipaddr.is_private
            ):
                return fallback
        return candidate

    def target_prefers_private_media(self, remote_ip=None):
        target = str(remote_ip or "").strip()
        if not target:
            return False
        if self.is_private_address(target):
            return True
        resolved = self.resolve_host_ips(target)
        return bool(resolved) and all(self.is_private_address(item) for item in resolved)

    def sip_nat_should_advertise(self, remote_ip=None, local_ip=None, nat_mode=None, force_external=False):
        mode = self.effective_nat_mode(nat_mode)
        if force_external:
            mode = "yes"
        if mode == "no":
            return False
        if mode == "yes":
            return True
        if self.target_prefers_private_media(remote_ip):
            return False
        if self.sip_external_ipv4_mode() == "manual" and self.sip_manual_external_ipv4():
            return True
        local_ip = str(local_ip or "").strip() or self.local_ip_for(remote_ip or "127.0.0.1")
        return self.is_private_address(local_ip)

    def advertised_ip_for(self, remote_ip=None, force_external=False, nat_mode=None):
        local_ip = self.local_ip_for(remote_ip or "127.0.0.1")
        mode = self.effective_nat_mode(nat_mode)
        if self.sip_nat_should_advertise(remote_ip, local_ip, nat_mode=mode, force_external=force_external):
            external = self.sip_external_ipv4(force=force_external or mode == "yes")
            if external:
                return external
        return local_ip

    def bind_rtp_socket(self, with_rtcp=False):
        start, end = self.sip_rtp_port_range()
        if start > end:
            raise SipCongestionError(f"No available even SIP RTP UDP ports in configured range {start}-{end}")
        count = ((end - start) // 2) + 1
        base = self.rtp_port_cursor if self.rtp_port_cursor is not None and start <= self.rtp_port_cursor <= end else start
        if base % 2:
            base += 1
        if base > end:
            base = start
        base_index = (base - start) // 2
        for offset in range(count):
            port = start + (((base_index + offset) % count) * 2)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if with_rtcp else None
            try:
                sock.bind(("0.0.0.0", port))
                if control:
                    control.bind(("0.0.0.0", port + 1))
                    control.settimeout(.25)
                sock.settimeout(0.25)
                self.rtp_port_cursor = port + 2 if port + 2 <= end else start
                sip_debug(f"rtp bind local={sip_sockname(sock)} range={start}-{end}")
                return (sock, control) if control else sock
            except OSError:
                if control:
                    control.close()
                try:
                    sock.close()
                except Exception:
                    pass
        raise SipCongestionError(f"No available SIP RTP UDP ports in configured range {start}-{end}")

    def attach_session_media_socket(self, session, new_socket):
        closed = set()
        for attr in ("socket", "local_sock", "sock"):
            try:
                current = getattr(session, attr, None)
            except Exception:
                current = None
            if current is not None and current is not new_socket and id(current) not in closed:
                closed.add(id(current))
                try:
                    current.close()
                except Exception:
                    pass
        if hasattr(session, "socket"):
            session.socket = new_socket
        if hasattr(session, "local_sock"):
            session.local_sock = new_socket
        if hasattr(session, "sock"):
            session.sock = new_socket
        session.local_port = new_socket.getsockname()[1]
        sip_debug(f"session media bind session={session.__class__.__name__} local={sip_sockname(new_socket)}")
        return session.local_port

    def bind_session_media(self, session):
        return self.attach_session_media_socket(session, self.bind_rtp_socket())

    def session_media_socket(self, session):
        for attr in ("socket", "local_sock", "sock"):
            sock = getattr(session, attr, None)
            if sock is not None:
                return sock
        return None

    def advertised_rtp_address_for_socket(self, sock, remote_ip, nat_mode=None, preferred_public_ip=None):
        local_ip = self.local_ip_for(remote_ip or "127.0.0.1")
        advertised_ip = self.advertised_ip_for(remote_ip, nat_mode=nat_mode)
        preferred_public_ip = str(preferred_public_ip or "").strip()
        if preferred_public_ip and self.sip_nat_should_advertise(remote_ip, local_ip, nat_mode=nat_mode):
            try:
                preferred_addr = ipaddress.ip_address(preferred_public_ip)
            except Exception:
                preferred_addr = None
            if preferred_addr is not None and not (
                preferred_addr.is_unspecified
                or preferred_addr.is_loopback
                or preferred_addr.is_multicast
                or preferred_addr.is_link_local
                or preferred_addr.is_private
            ):
                advertised_ip = preferred_public_ip
        if sock is None:
            return advertised_ip, 0
        try:
            local_port = safe_int(sock.getsockname()[1], 0)
        except Exception:
            local_port = 0
        advertised_port = local_port
        sip_debug(
            f"rtp advertise local={local_ip}:{local_port} advertised={advertised_ip}:{advertised_port} "
            f"nat={'yes' if advertised_ip != local_ip else 'no'} remote={remote_ip}"
        )
        return advertised_ip, advertised_port

    def outbound_media_address_for_route(self, sock, route, local_media_ip, local_sip_ip, nat_mode=None):
        route = route or {}
        remote_ip = route.get("host")
        advertised_media_ip, advertised_media_port = self.advertised_rtp_address_for_socket(
            sock,
            remote_ip,
            nat_mode=nat_mode,
            preferred_public_ip=local_sip_ip,
        )
        transport = str(route.get("transport") or "udp").strip().lower()
        local_media_ip = str(local_media_ip or "").strip()
        if (
            transport in {"tcp", "tls"}
            and local_media_ip
            and self.sip_nat_should_advertise(remote_ip, local_media_ip, nat_mode=nat_mode)
            and self.is_private_address(local_media_ip)
        ):
            advertised_media_ip = local_media_ip
        return advertised_media_ip, advertised_media_port

    def inbound_media_address_for_source(self, sock, remote_ip, local_media_ip, local_sip_ip, transport="udp", nat_mode=None):
        advertised_media_ip, advertised_media_port = self.advertised_rtp_address_for_socket(
            sock,
            remote_ip,
            nat_mode=nat_mode,
            preferred_public_ip=local_sip_ip,
        )
        transport = str(transport or "udp").strip().lower()
        local_media_ip = str(local_media_ip or "").strip()
        if (
            transport in {"tcp", "tls"}
            and local_media_ip
            and self.sip_nat_should_advertise(remote_ip, local_media_ip, nat_mode=nat_mode)
            and self.is_private_address(local_media_ip)
        ):
            advertised_media_ip = local_media_ip
        return advertised_media_ip, advertised_media_port

    def parse_servers_json(self, raw):
        if raw in (None, ""):
            return []
        if isinstance(raw, list):
            return list(raw)
        candidate = raw
        for _ in range(3):
            if isinstance(candidate, list):
                return list(candidate)
            if isinstance(candidate, dict):
                if isinstance(candidate.get("servers"), list):
                    candidate = candidate.get("servers")
                    continue
                if any(key in candidate for key in ("server", "host", "address")):
                    return [candidate]
                return []
            try:
                candidate = json.loads(candidate)
            except Exception:
                return []
        return []

    def clean_trunk_server(self, item):
        if not isinstance(item, dict):
            return None
        server = str(item.get("server") or item.get("host") or item.get("address") or "").strip()
        if not server:
            return None
        transport = str(item.get("transport") or "udp").strip().lower()
        if transport not in {"dns", "udp", "tcp", "tls"}:
            transport = "udp"
        default_port = 5061 if transport == "tls" else 5060
        port = safe_int(item.get("port"), default_port)
        if port < 1 or port > 65535:
            port = default_port
        expires = safe_int(item.get("expires"), 300)
        if expires < 60:
            expires = 60
        if expires > 86400:
            expires = 86400
        return {
            "server": server,
            "outbound_proxy": str(item.get("outbound_proxy") or item.get("proxy") or "").strip(),
            "transport": transport,
            "port": port,
            "expires": expires,
        }

    def is_outbound_trunk_row(self, row):
        auth_type = str(row.get("auth") or "").upper()
        trunk_type = str(row.get("trunk_type") or "").upper()
        if auth_type == "OUTBOUND" or trunk_type == "OUTBOUND_AUTH":
            return True
        return any(self.clean_trunk_server(item) for item in self.parse_servers_json(row.get("servers_json"))[:8])

    def fetch_outbound_trunks(self):
        conn = self.connect_db()
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                try:
                    select_columns = self.sip_trunk_select_columns()
                    cur.execute(
                        f"SELECT {select_columns} FROM `sip-trunks` "
                        f"WHERE COALESCE(`servers_json`,'')<>'' OR `auth`='OUTBOUND' OR `trunk_type`='OUTBOUND_AUTH' "
                        f"ORDER BY `id` ASC"
                    )
                    rows = cur.fetchall()
                except Exception:
                    traceback.print_exc()
                    return []
        finally:
            conn.close()
        results = []
        for row in rows:
            if not self.is_outbound_trunk_row(row):
                continue
            servers = []
            for item in self.parse_servers_json(row.get("servers_json"))[:8]:
                clean = self.clean_trunk_server(item)
                if clean:
                    servers.append(clean)
            if not servers:
                continue
            row["servers"] = servers
            row["outbound_nat"] = str(row.get("outbound_nat") or "auto").strip().lower()
            results.append(row)
        return results

    def outbound_trunk_config_signature(self, row):
        return json.dumps(
            {
                "username": str(row.get("username") or "").strip(),
                "password": str(row.get("password") or ""),
                "outbound_nat": str(row.get("outbound_nat") or "auto").strip().lower(),
                "servers": row.get("servers") or [],
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def fetch_trunk_row(self, trunk_id):
        if trunk_id == freepbx.TRUNK or str(trunk_id).startswith(freepbx.ORIGIN_PREFIX):
            return freepbx.virtual_trunk()
        raw_trunk_id = trunk_id
        trunk_id_text = str(trunk_id or "").strip()
        trunk_id_int = safe_int(trunk_id_text, 0)
        conn = self.connect_db()
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                select_columns = self.sip_trunk_select_columns()
                if trunk_id_int > 0:
                    cur.execute(
                        f"SELECT {select_columns} FROM `sip-trunks` WHERE `id`=%s LIMIT 1",
                        (trunk_id_int,),
                    )
                else:
                    cur.execute(
                        f"SELECT {select_columns} FROM `sip-trunks` WHERE `id`=%s LIMIT 1",
                        (trunk_id_text,),
                    )
                row = cur.fetchone()
                if not row and trunk_id_text:
                    cur.execute(
                        f"SELECT {select_columns} FROM `sip-trunks` WHERE CAST(`id` AS CHAR)=%s LIMIT 1",
                        (trunk_id_text,),
                    )
                    row = cur.fetchone()
        finally:
            conn.close()
        sip_debug(
            f"fetch_trunk_row requested={raw_trunk_id!r} normalized={trunk_id_text!r} "
            f"numeric={trunk_id_int} found={'yes' if row else 'no'}"
        )
        if row and self.is_outbound_trunk_row(row):
            row["servers"] = [clean for clean in (self.clean_trunk_server(item) for item in self.parse_servers_json(row.get("servers_json"))[:8]) if clean]
        return row

    def dns_service_candidates(self, domain):
        if dns is None:
            return []
        resolver = dns.resolver.Resolver()
        candidates = []
        try:
            naptr_answers = resolver.resolve(domain, "NAPTR")
        except Exception:
            naptr_answers = []
        for answer in naptr_answers:
            service = str(getattr(answer, "service", "")).upper()
            replacement = str(getattr(answer, "replacement", "")).rstrip(".")
            order = int(getattr(answer, "order", 0))
            preference = int(getattr(answer, "preference", 0))
            if service == "SIPS+D2T":
                candidates.append((order, preference, "_sips._tcp", "tls"))
            elif service == "SIP+D2T":
                candidates.append((order, preference, "_sip._tcp", "tcp"))
            elif service == "SIP+D2U":
                candidates.append((order, preference, "_sip._udp", "udp"))
            elif replacement:
                candidates.append((order, preference, replacement, "udp"))
        if not candidates:
            candidates = [
                (0, 0, "_sip._udp", "udp"),
                (1, 0, "_sip._tcp", "tcp"),
                (2, 0, "_sips._tcp", "tls"),
            ]
        routes = []
        for _, _, service_name, transport in sorted(candidates):
            query_name = service_name if service_name.startswith("_") else service_name
            target_name = f"{query_name}.{domain}" if query_name.startswith("_") else query_name
            try:
                answers = resolver.resolve(target_name, "SRV")
            except Exception:
                continue
            for answer in sorted(answers, key=lambda item: (int(getattr(item, "priority", 0)), -int(getattr(item, "weight", 0)))):
                routes.append(
                    {
                        "host": str(getattr(answer, "target", "")).rstrip("."),
                        "port": int(getattr(answer, "port", 5061 if transport == "tls" else 5060)),
                        "transport": transport,
                    }
                )
            if routes:
                break
        return routes

    def resolve_trunk_server_routes(self, server_row):
        transport = str(server_row.get("transport") or "udp").strip().lower()
        domain = str(server_row.get("server") or "").strip()
        host = str(server_row.get("outbound_proxy") or domain).strip()
        port = safe_int(server_row.get("port"), 5061 if transport == "tls" else 5060)
        uses_outbound_proxy = bool(str(server_row.get("outbound_proxy") or "").strip())
        if not host:
            return []
        if transport != "dns":
            return [{
                "host": host,
                "port": port,
                "transport": transport,
                "domain": domain or host,
                "is_outbound_proxy": uses_outbound_proxy,
            }]
        routes = self.dns_service_candidates(host)
        if routes:
            for route in routes:
                route["domain"] = domain or host
                route["is_outbound_proxy"] = uses_outbound_proxy
            return routes
        return [{
            "host": host,
            "port": 5060,
            "transport": "udp",
            "domain": domain or host,
            "is_outbound_proxy": uses_outbound_proxy,
        }]

    def route_domain(self, route):
        return str(route.get("domain") or route.get("host") or "").strip()

    def local_signaling_address(self, route, state=None, force_external=False, nat_mode=None):
        domain = self.route_domain(route)
        transport = str(route.get("transport") or "udp").strip().lower()
        mode = self.effective_nat_mode(nat_mode)
        default_ip = self.advertised_ip_for(domain or route.get("host"), force_external=force_external, nat_mode=nat_mode)
        default_port = self.active_port or 5060
        if transport in {"tcp", "tls"}:
            if state is not None:
                conn = state.get("conn")
                if conn is not None:
                    try:
                        conn_ip, conn_port = conn.getsockname()[:2]
                        if conn_ip:
                            return str(conn_ip), safe_int(conn_port, default_port)
                    except Exception:
                        pass
                public_ip = str(state.get("public_signaling_ip") or "").strip()
                public_port = safe_int(state.get("public_signaling_port"), 0)
                if mode != "no" and public_ip and public_port > 0:
                    return public_ip, public_port
            return default_ip, default_port
        if transport == "udp" and state is not None:
            public_ip = str(state.get("public_signaling_ip") or "").strip()
            public_port = safe_int(state.get("public_signaling_port"), 0)
            if mode != "no" and public_ip and public_port > 0:
                return public_ip, public_port
        return (default_ip, default_port)

    def outbound_state_for_connection(self, conn):
        if conn is None:
            return None
        with self.outbound_lock:
            states = list(self.outbound_trunks.values())
        for state in states:
            if state.get("conn") is conn:
                return state
        return None

    def inbound_dialog_addresses(self, remote_ip, transport="udp", conn=None, nat_mode=None):
        mode = clean_nat_mode(nat_mode if nat_mode is not None else self.sip_nat_mode(), "auto")
        local_media_ip = self.advertised_ip_for(remote_ip, nat_mode=mode)
        local_sip_ip = local_media_ip
        local_sip_port = self.active_port or 5060
        if str(transport or "").strip().lower() in {"tcp", "tls"} and conn is not None:
            actual_port = local_sip_port
            conn_ip = ""
            try:
                conn_ip, conn_port = conn.getsockname()[:2]
                actual_port = safe_int(conn_port, local_sip_port)
            except Exception:
                pass
            if conn_ip:
                return str(conn_ip), actual_port, local_media_ip
        return local_sip_ip, local_sip_port, local_media_ip

    def inbound_response_address(self, source_ip, transport="udp", conn=None, nat_mode=None):
        mode = clean_nat_mode(nat_mode if nat_mode is not None else self.sip_nat_mode(), "auto")
        advertised_ip = self.advertised_ip_for(source_ip, nat_mode=mode)
        advertised_port = self.active_port or 5060
        transport = str(transport or "udp").strip().lower()
        if transport in {"tcp", "tls"} and conn is not None:
            try:
                conn_ip, conn_port = conn.getsockname()[:2]
                if conn_ip:
                    return str(conn_ip), safe_int(conn_port, advertised_port)
            except Exception:
                pass
        return advertised_ip, advertised_port

    def parse_via_public_mapping(self, via_value):
        raw = str(via_value or "").strip()
        if not raw:
            return "", 0
        received_match = re.search(r"(?:^|[;,\s])received=([^;,\s]+)", raw, re.IGNORECASE)
        rport_match = re.search(r"(?:^|[;,\s])rport=(\d+)", raw, re.IGNORECASE)
        public_ip = str(received_match.group(1) if received_match else "").strip()
        public_port = safe_int(rport_match.group(1) if rport_match else 0, 0)
        return public_ip, public_port

    def learn_signaling_mapping_from_response(self, response, state=None, call=None):
        headers = (response or {}).get("headers") or {}
        public_ip, public_port = self.parse_via_public_mapping(headers.get("via", ""))
        if not public_ip or public_port <= 0:
            return "", 0
        if state is not None:
            state["public_signaling_ip"] = public_ip
            state["public_signaling_port"] = public_port
        if call is not None:
            transport = str(getattr(call, "transport", "") or "").strip().lower()
            if transport not in {"tcp", "tls"}:
                call.local_sip_ip = public_ip
                call.local_sip_port = public_port
        return public_ip, public_port

    def extract_basic_credentials(self, headers):
        for header_name in ("Authorization", "Proxy-Authorization"):
            value = self.get_first(headers, header_name)
            if not value:
                continue
            parts = value.split(None, 1)
            if len(parts) != 2:
                continue
            scheme = parts[0].strip().lower()
            if scheme != "basic":
                continue
            try:
                decoded = base64.b64decode(parts[1].strip()).decode("utf-8", errors="ignore")
                if ":" in decoded:
                    username, password = decoded.split(":", 1)
                    return username, password
            except:
                pass
        return None, None

    def extract_username_from_auth(self, headers):
        auth_header = self.get_first(headers, "Authorization")
        if not auth_header:
            return None
        if auth_header.lower().startswith("digest"):
            auth_str = auth_header[6:].strip()
            matches = re.findall(r'username\s*=\s*(?:"([^"]+)"|([^,]+))', auth_str, re.IGNORECASE)
            if matches:
                return matches[0][0] if matches[0][0] else matches[0][1]
        else:
            user, _ = self.extract_basic_credentials(headers)
            return user
        return None

    def trunk_user_agent(self, headers):
        return self.get_first(headers, "User-Agent") or self.get_first(headers, "Server") or "Unknown"

    def mark_authorized_trunk_seen(self, method, ipaddr, headers, transport="udp"):
        user_agent = self.trunk_user_agent(headers)
        conn_transport = str(transport or "udp").strip().lower() or "udp"
        if auth.auth_ip(ipaddr):
            auth.update_trunk_status_by_ip(ipaddr, f"Online, '{user_agent}'")
            _auth_update_trunk_connection_by_ip(ipaddr, ipaddr, conn_transport)
            return
        username = self.extract_username_from_auth(headers)
        if username and self.ip_allowed(method, ipaddr, headers=headers):
            auth.update_trunk_status_by_user(username, f"{ipaddr}, '{user_agent}'")
            _auth_update_trunk_connection_by_user(username, ipaddr, conn_transport)

    def sip_trunk_hold_behavior(self, ipaddr, headers):
        behavior_columns = ("holdbehabior", "hold-behavipr", "holdbehavior", "holdbehaviour", "hold-behavior")
        username = self.extract_username_from_auth(headers) if headers else None
        try:
            conn = self.connect_db()
            try:
                with conn.cursor(pymysql.cursors.DictCursor) as cur:
                    existing = set()
                    try:
                        cur.execute("SHOW COLUMNS FROM `sip-trunks`")
                        existing = {str(row.get("Field") or row.get("field") or "") for row in cur.fetchall()}
                    except Exception:
                        return "passrtp"
                    behavior_column = next((col for col in behavior_columns if col in existing), None)
                    if not behavior_column:
                        return "passrtp"
                    cur.execute(f"SELECT `auth`, `username`, `ipaddr`, `{behavior_column}` AS hold_behavior FROM `sip-trunks`")
                    rows = cur.fetchall()
            finally:
                conn.close()
        except Exception:
            return "passrtp"

        selected = None
        if username:
            for row in rows:
                if str(row.get("auth") or "").upper() == "USERPASS" and str(row.get("username") or "") == username:
                    selected = row
                    break
        if selected is None:
            for row in rows:
                if str(row.get("auth") or "").upper() == "IP" and auth.ip_match(ipaddr, str(row.get("ipaddr") or "")):
                    selected = row
                    break

        behavior = str((selected or {}).get("hold_behavior") or "passrtp").strip().lower()
        if behavior not in ("passrtp", "pausertp", "endcall"):
            return "passrtp"
        return behavior

    def ip_allowed(self, method, ipaddr, headers=None, allow_ip=True):
        trunk = freepbx.virtual_trunk()
        if trunk and headers:
            field = "To" if method == "REGISTER" else "From"
            account = self.request_user_from_uri(self.get_first(headers, field))
            if trunk["username"] in (account, self.extract_username_from_auth(headers)):
                allow_ip = False
        if allow_ip and auth.auth_ip(ipaddr):
            return True

        if headers:
            auth_header = self.get_first(headers, "Authorization")
            if not auth_header:
                return False

            if not auth_header.lower().startswith("digest"):
                username, password = self.extract_basic_credentials(headers)
                if username and password:
                    passwords, allowed_ip = auth.passwords_for_user(username)
                    if password in passwords:
                        if not allowed_ip or allowed_ip in ("0.0.0.0", "0.0.0.0/0", "") or auth.ip_match(ipaddr, allowed_ip):
                            return True
                return False

            auth_str = auth_header[6:].strip()
            creds = {}
            matches = re.findall(r'(\w+)\s*=\s*(?:"([^"]+)"|([^,]+))', auth_str)
            for match in matches:
                key = match[0].lower()
                val = match[1] if match[1] else match[2]
                creds[key] = val

            username = creds.get('username')
            realm = creds.get('realm')
            nonce = creds.get('nonce')
            uri = creds.get('uri')
            response = creds.get('response')
            qop = creds.get('qop')
            nc = creds.get('nc')
            cnonce = creds.get('cnonce')

            if not all([username, realm, nonce, uri, response]):
                return False

            passwords, allowed_ip = auth.passwords_for_user(username)
            if not passwords:
                return False

            if allowed_ip and allowed_ip not in ("0.0.0.0", "0.0.0.0/0", ""):
                if not auth.ip_match(ipaddr, allowed_ip):
                    return False

            for db_password in passwords:
                ha1 = hashlib.md5(f"{username}:{realm}:{db_password}".encode('utf-8')).hexdigest()
                ha2 = hashlib.md5(f"{method}:{uri}".encode('utf-8')).hexdigest()

                if qop and qop.lower() in ('auth', 'auth-int'):
                    if not all([nc, cnonce]):
                        return False
                    expected_response = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode('utf-8')).hexdigest()
                else:
                    expected_response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode('utf-8')).hexdigest()

                if response == expected_response:
                    return True

        return False

    def get_endpoint_trigger(self, extension, origin=None, speaker_caller=None, *, disa_outbound=None):
        try:
            conn = self.connect_db()
            try:
                with conn.cursor() as cur:
                    passcode_expr = "NULL"
                    for col in ("passcode", "passocde"):
                        try:
                            cur.execute("SHOW COLUMNS FROM `endpoints-input-siptrunk` LIKE %s", (col,))
                            if cur.fetchone() is not None:
                                passcode_expr = f"d.`{col}`"
                                break
                        except:
                            pass

                    pbx = str(origin).startswith(freepbx.ORIGIN_PREFIX)
                    scope = freepbx.access_for(origin) if pbx else ()
                    if pbx and scope == ():
                        return "not_found", None, None, None, None
                    device = None if pbx else sip_routes.device(cur, origin)
                    number = extension.replace("%23", "#")
                    outbound = None
                    caller_name = ""
                    access = ""
                    if device:
                        caller_name, caller_number, access, kind = device
                        if speaker_caller is not None and caller_number:
                            speaker_caller.update(cid=str(caller_number), cnam=" ".join(str(caller_name or "").splitlines()).strip())
                            if kind in ("phone", "consoleata") and speaker_caller["cnam"]:
                                speaker_caller["sender"] = speaker_caller["cnam"]
                    if provisioning.PHONE_KEY_ADDRESS.fullmatch(number):
                        action = provisioning.resolve_phone_key(cur, origin, number) if device else None
                        return action or ("not_found", None, None, None, None)
                    if device and provisioning.EXTRA_PHONE_KEY_DIAL_ADDRESS.fullmatch(number):
                        action = provisioning.resolve_phone_key(cur, origin, number)
                        if action:
                            return action
                    if not pbx and (disa_outbound is True or (disa_outbound is None and device)):
                        route_access = (access or "") if device else sip_routes.origin_partitions(cur, origin)
                        if route_access is not None:
                            outbound = sip_routes.best(cur, route_access, number)
                    join, scope_sql, scope_params = self.dialplan_scope(origin)
                    cur.execute(
                        f"SELECT d.`trigger`, {passcode_expr}, d.`group`, COALESCE(d.speaker_id,p.speaker_id), d.priority "
                        "FROM `endpoints-input-siptrunk` d LEFT JOIN `endpoints-input-siptrunk` p ON p.id=d.parent_id "
                        f"{join} WHERE {scope_sql} AND d.extension IN (%s,%s) "
                        "ORDER BY d.priority DESC,d.id",
                        (*scope_params, number, number.replace("#", "%23")),
                    )
                    missing = "not_found"
                    for trigger, passcode, groups, speaker, priority in cur.fetchall():
                        if outbound and outbound[0] > priority:
                            break
                        if device and str(trigger).startswith("nightringer:"):
                            continue
                        speaker_name = None
                        if str(trigger).startswith("intercom:"):
                            ids = trigger.rsplit(":", 1)[-1]
                            cur.execute("SELECT username,name FROM `sip-trunks` WHERE speaker_delay IS NOT NULL AND FIND_IN_SET(id,%s)", (ids,))
                            devices = cur.fetchall()
                            with self.lock:
                                now = time.time()
                                available = any(username in self.registration_peers and self.registrations.get(username, 0) > now
                                                for username, _ in devices)
                            if not available:
                                missing = "unavailable"
                                continue
                            if speaker and trigger == f"intercom:open:{speaker}":
                                trigger = f"intercom:direct:{speaker}"
                                speaker_name = devices[0][1]
                        return "found", trigger, passcode, groups, speaker_name
                    if outbound:
                        if outbound[2] and speaker_caller is not None:
                            speaker_caller.update(cid=outbound[2], cnam=" ".join(str(caller_name or "").splitlines()).strip())
                        return "found", f"intercom:outbound:{outbound[1]}:{number}", None, None, None
                    return missing, None, None, None, None
            finally:
                conn.close()
        except Exception:
            return "error", None, None, None, None

    def dialplan_scope(self, origin):
        if str(origin).startswith(freepbx.ORIGIN_PREFIX):
            access = freepbx.access_for(origin)
            join = "JOIN sip_partitions ops_partition ON ops_partition.id=d.partition_id"
            scope = "ops_partition.name<>%s"
            if access is None:
                return join, scope, (freepbx.PARTITION,)
            return join, scope + " AND FIND_IN_SET(d.partition_id,%s)", (freepbx.PARTITION, ",".join(access))
        return (
            "JOIN `sip-trunks` t ON t.id=%s",
            "(COALESCE(t.partition_ids,'')='' OR FIND_IN_SET(d.partition_id,t.partition_ids))",
            (origin,),
        )

    def get_disa_extensions(self, entry_extension, origin, allow_outbound):
        try:
            conn = self.connect_db()
            try:
                with conn.cursor() as cur:
                    join, scope_sql, scope_params = self.dialplan_scope(origin)
                    cur.execute(
                        f"SELECT DISTINCT d.extension FROM `endpoints-input-siptrunk` d {join} "
                        f"WHERE {scope_sql} "
                        "AND d.extension NOT IN (%s, %s)",
                        (*scope_params, entry_extension, entry_extension.replace("#", "%23")),
                    )
                    numbers = [row[0] for row in cur.fetchall()]
                    pbx = str(origin).startswith(freepbx.ORIGIN_PREFIX)
                    access = sip_routes.origin_partitions(cur, origin) if allow_outbound and not pbx else None
                    if access is not None:
                        for _, _, rules, _ in sip_routes.choices(cur, access):
                            numbers.extend(rules)
                    return numbers
            finally:
                conn.close()
        except pymysql.MySQLError as exc:
            print_developer_log(f"DISA extension lookup failed ({type(exc).__name__})")
            return []

    def log_packet(self, direction, addr, data, transport):
        try:
            text = data if isinstance(data, str) else data.decode("utf-8", errors="ignore")
            if not text.strip():
                return
            timestamp = time.strftime("%H:%M:%S")
            print_developer_log(f"\n[{timestamp}] {direction} {transport.upper()} {addr[0]}:{addr[1]}")
            print("-" * 60)
            print(text.strip())
            print("-" * 60)
        except Exception:
            pass

    def parse_request(self, raw):
        head_bytes, body_bytes = sip_split_message(raw)
        lines = sip_header_lines(head_bytes)
        if not lines:
            return None, None, None, [], ""
        req_line = lines[0].split(" ", 2)
        if len(req_line) < 2:
            return None, None, None, [], ""
        method = req_line[0]
        uri = req_line[1]
        version = req_line[2] if len(req_line) > 2 else ""
        headers = sip_header_tuples_from_lines(lines)
        content_length_found = False
        content_length = 0
        for name, value in headers:
            if name.lower() in sip_header_lookup_names("Content-Length"):
                content_length_found = True
                content_length = sip_content_length(value)
                break
        if content_length_found and content_length > 0:
            body_bytes = body_bytes[:content_length]
        elif content_length_found and content_length == 0 and not body_bytes.lstrip().startswith(b"v="):
            body_bytes = b""
        body = body_bytes.decode("utf-8", errors="ignore")
        return method.upper(), uri, version, headers, body

    def get_first(self, headers, name):
        lookup_names = sip_header_lookup_names(name)
        for k, v in headers:
            if str(k or "").strip().lower() in lookup_names:
                return v
        return ""

    def get_all(self, headers, name):
        lookup_names = sip_header_lookup_names(name)
        return [v for k, v in headers if str(k or "").strip().lower() in lookup_names]

    def local_ip_for(self, remote_ip):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((remote_ip, 9))
            return sock.getsockname()[0]
        except:
            return "127.0.0.1"
        finally:
            sock.close()

    def sip_uri_from_header(self, value):
        raw = str(value or "").strip()
        match = re.search(r'<([^>]+)>', raw)
        if match:
            return match.group(1).strip()
        if "," in raw:
            raw = raw.split(",", 1)[0].strip()
        return raw.split(";", 1)[0].strip() if raw.lower().startswith("sip:") else raw

    def request_user_from_uri(self, uri):
        raw_uri = self.sip_uri_from_header(uri)
        if not raw_uri:
            return ""
        target = re.sub(r'^(?:sips?|tel):', '', raw_uri, flags=re.IGNORECASE)
        user_part = target.rsplit("@", 1)[0] if "@" in target else target
        user_part = user_part.split(";", 1)[0].strip()
        return urllib.parse.unquote(user_part)

    def parse_sip_target(self, value, fallback_ip=None, fallback_port=5060, fallback_transport="udp"):
        uri = self.sip_uri_from_header(value)
        if not uri:
            return fallback_ip, fallback_port, fallback_transport
        target = re.sub(r'^sips?:', '', uri, flags=re.IGNORECASE)
        address_part, *param_parts = target.split(";")
        params = ";".join(param_parts)
        if "@" in address_part:
            address_part = address_part.rsplit("@", 1)[1]
        host = fallback_ip
        port = fallback_port
        if address_part.startswith("[") and "]" in address_part:
            host = address_part[1:address_part.index("]")]
            rest = address_part[address_part.index("]") + 1:]
            if rest.startswith(":"):
                try:
                    port = int(rest[1:])
                except ValueError:
                    port = fallback_port
        elif ":" in address_part:
            host_part, port_part = address_part.rsplit(":", 1)
            host = host_part or fallback_ip
            try:
                port = int(port_part)
            except ValueError:
                port = fallback_port
        elif address_part:
            host = address_part
        transport = fallback_transport
        match = re.search(r'(?:^|;)transport=([^;]+)', params, re.IGNORECASE)
        if match:
            transport = match.group(1).lower()
        return host, port, transport

    def response_target_for_request(self, headers, source_ip, source_port, transport="udp", conn=None):
        contact = self.get_first(headers, "Contact")
        host, port, contact_transport = self.parse_sip_target(
            contact,
            fallback_ip=source_ip,
            fallback_port=source_port,
            fallback_transport=transport,
        )
        chosen_transport = str(contact_transport or transport or "udp").strip().lower()
        if chosen_transport in {"tcp", "tls"} and conn is not None:
            try:
                conn_ip, conn_port = conn.getsockname()[:2]
                if conn_ip:
                    return str(conn_ip), safe_int(conn_port, source_port or self.active_port or 5060), chosen_transport
            except Exception:
                pass
        return self.normalize_sdp_media_ip(host or source_ip, source_ip, nat_mode=self.sip_nat_mode()), safe_int(port, source_port or self.active_port or 5060), chosen_transport

    def parse_via_sent_by(self, via_value):
        raw = str(via_value or "").strip()
        parts = raw.split(None, 2)
        if len(parts) < 2:
            return "", 0
        sent_by = parts[1].split(";", 1)[0].split(",", 1)[0].strip()
        host = sent_by
        port = 5060
        if sent_by.startswith("[") and "]" in sent_by:
            host = sent_by[1:sent_by.index("]")]
            rest = sent_by[sent_by.index("]") + 1:]
            if rest.startswith(":"):
                port = safe_int(rest[1:], 5060)
        elif ":" in sent_by:
            host_part, port_part = sent_by.rsplit(":", 1)
            host = host_part.strip() or host
            port = safe_int(port_part, 5060)
        return host, port

    def set_via_param(self, via_value, name, value):
        first, sep, rest = str(via_value or "").partition(",")
        pattern = re.compile(rf"(;{re.escape(name)})(?:=[^;,\s]*)?", re.IGNORECASE)
        replacement = rf"\1={value}"
        if pattern.search(first):
            first = pattern.sub(replacement, first, count=1)
        else:
            first = f"{first};{name}={value}"
        return first + sep + rest

    def nat_annotate_request_headers(self, headers, source_ip, source_port, transport="udp"):
        if str(transport or "").strip().lower() != "udp":
            return headers
        source_ip = str(source_ip or "").strip()
        source_port = safe_int(source_port, 0)
        if not source_ip or source_port <= 0:
            return headers
        annotated = []
        top_via_done = False
        for name, value in headers:
            if not top_via_done and str(name or "").strip().lower() in sip_header_lookup_names("Via"):
                via = str(value or "")
                sent_host, _sent_port = self.parse_via_sent_by(via)
                nat_detected = bool(sent_host and sent_host != source_ip)
                if sent_host and sent_host != source_ip:
                    via = self.set_via_param(via, "received", source_ip)
                try:
                    mode = self.sip_nat_mode()
                except Exception:
                    mode = "auto"
                force_rport = mode == "yes" or (mode == "auto" and nat_detected)
                if force_rport or re.search(r"(?:^|;)\s*rport(?:[;=,\s]|$)", via, re.IGNORECASE):
                    via = self.set_via_param(via, "rport", source_port)
                annotated.append((name, via))
                top_via_done = True
            else:
                annotated.append((name, value))
        return annotated

    def normalize_dialog_contact(self, contact, source_ip, source_port, transport="udp", nat_mode=None):
        fallback_transport = str(transport or "udp").strip().lower() or "udp"
        fallback_port = safe_int(source_port, 5060)
        source_ip = str(source_ip or "").strip()
        raw_contact = str(contact or "").strip()
        if not raw_contact:
            return f"<sip:{source_ip}:{fallback_port};transport={fallback_transport}>"
        uri = self.sip_uri_from_header(raw_contact)
        if not uri:
            return f"<sip:{source_ip}:{fallback_port};transport={fallback_transport}>"
        host, port, uri_transport = self.parse_sip_target(
            uri,
            fallback_ip=source_ip,
            fallback_port=fallback_port,
            fallback_transport=fallback_transport,
        )
        host = str(host or "").strip()
        port = safe_int(port, fallback_port)
        normalized_host = self.normalize_sdp_media_ip(host, source_ip, nat_mode=nat_mode)
        if normalized_host == host:
            return raw_contact
        if fallback_transport == "udp":
            port = fallback_port
        target = re.sub(r'^sips?:', '', uri, flags=re.IGNORECASE)
        address_part, *param_parts = target.split(";")
        param_suffix = ";" + ";".join(param_parts) if param_parts else ""
        user_prefix = ""
        if "@" in address_part:
            user_prefix = address_part.rsplit("@", 1)[0] + "@"
        scheme = "sips" if uri.lower().startswith("sips:") else "sip"
        final_transport = str(uri_transport or fallback_transport or "udp").strip().lower()
        if "transport=" not in param_suffix.lower():
            param_suffix += f";transport={final_transport}"
        return f"<{scheme}:{user_prefix}{normalized_host}:{port}{param_suffix}>"

    def bye_network_target(self, call):
        route_set = list(call.get("record_routes") or [])
        target_source = route_set[0] if route_set else call.get("contact")
        host, port, transport = self.parse_sip_target(
            target_source,
            fallback_ip=call.get("remote_sip_ip"),
            fallback_port=call.get("remote_sip_port") or 5060,
            fallback_transport=call.get("transport") or "udp",
        )
        fallback_ip = str(call.get("remote_sip_ip") or "").strip()
        host = str(host or "").strip()
        nat_mode = call.get("nat_mode")
        if host:
            normalized_host = self.normalize_sdp_media_ip(host, fallback_ip, nat_mode=nat_mode)
            if normalized_host:
                if normalized_host != host and (transport or "").lower() == "udp":
                    port = call.get("remote_sip_port") or port
                host = normalized_host
        return host or call.get("remote_sip_ip"), int(port or 5060), (transport or call.get("transport") or "udp").lower()

    def parse_sdp_offer(self, body, fallback_ip, nat_mode=None, codec_preferences=None, codec_payloads=None):
        session_ip = str(fallback_ip or "").strip()
        audio_ip = ""
        media_port = None
        has_video = False
        current_media = ""
        audio_payloads = []
        payload_codecs = {}
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("c=IN IP4 "):
                if current_media == "audio":
                    audio_ip = line[9:].strip()
                elif not current_media:
                    session_ip = line[9:].strip()
            elif line.startswith("m=audio "):
                current_media = "audio"
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        media_port = int(parts[1])
                    except:
                        media_port = None
                if len(parts) >= 4:
                    audio_payloads = [part.strip() for part in parts[3:] if str(part).strip()]
            elif current_media == "audio" and line.lower().startswith("a=rtpmap:"):
                payload_map = line[9:].strip()
                payload_token, _, codec_value = payload_map.partition(" ")
                codec_name = ""
                if codec_value:
                    normalized = codec_value.strip().upper()
                    if normalized.startswith("PCMU/8000"):
                        codec_name = "PCMU"
                    elif normalized.startswith("PCMA/8000"):
                        codec_name = "PCMA"
                    elif normalized.startswith("G722/8000") or normalized.startswith("G722/16000"):
                        codec_name = "G722"
                    elif normalized.startswith("OPUS/48000"):
                        codec_name = "OPUS"
                    elif normalized.startswith("G7221/32000"):
                        codec_name = "G7221C"
                    elif normalized.startswith("G726-32/8000"):
                        codec_name = "G726-32"
                payload_type = str(payload_token or "").strip()
                if payload_type and codec_name:
                    payload_codecs[payload_type] = codec_name
            elif line.startswith("m=video "):
                current_media = "video"
                has_video = True
            elif line.startswith("m="):
                current_media = "other"
        media_ip = audio_ip or session_ip or str(fallback_ip or "").strip()
        offered_codecs = []
        offered_codec_payloads = []
        for payload in audio_payloads:
            codec_name = payload_codecs.get(payload, "")
            if not codec_name:
                codec_name = {
                    "0": "PCMU",
                    "2": "G726-32",
                    "8": "PCMA",
                    "9": "G722",
                }.get(payload, "")
            if not codec_name:
                continue
            offered_codecs.append(codec_name)
            try:
                payload_type = int(payload)
            except (TypeError, ValueError):
                continue
            if 0 <= payload_type <= 127:
                offered_codec_payloads.append((codec_name, payload_type))
                if codec_payloads is not None:
                    codec_payloads.setdefault(codec_name, payload_type)
        negotiated_codec = self.negotiate_sip_codec(offered_codecs, preferred_codecs=codec_preferences)
        negotiated_payload_type = int(SIP_CODEC_PAYLOADS[negotiated_codec]["payload_type"])
        for codec_name, payload_type in offered_codec_payloads:
            if codec_name == negotiated_codec:
                negotiated_payload_type = payload_type
                break
        return (
            self.normalize_sdp_media_ip(media_ip, fallback_ip, nat_mode=nat_mode),
            media_port,
            has_video,
            negotiated_codec,
            negotiated_payload_type,
        )

    def sdp_audio_connection_ip(self, body):
        session_ip = ""
        audio_ip = ""
        current_media = ""
        for raw_line in str(body or "").splitlines():
            line = raw_line.strip()
            if line.startswith("c=IN IP4 "):
                if current_media == "audio":
                    audio_ip = line[9:].strip()
                elif not current_media:
                    session_ip = line[9:].strip()
            elif line.startswith("m=audio "):
                current_media = "audio"
            elif line.startswith("m="):
                current_media = "other"
        return audio_ip or session_ip

    def sdp_media_needs_latching(self, body, fallback_ip, nat_mode=None):
        if self.effective_nat_mode(nat_mode) == "no":
            return False
        if not self.target_prefers_private_media(fallback_ip):
            return True
        media_ip = self.sdp_audio_connection_ip(body)
        if not media_ip:
            return False
        try:
            media_addr = ipaddress.ip_address(str(media_ip).strip())
        except Exception:
            return False
        if not (
            media_addr.is_private
            or media_addr.is_unspecified
            or media_addr.is_loopback
            or media_addr.is_link_local
        ):
            return False
        fallback = str(fallback_ip or "").strip()
        if not fallback:
            return True
        try:
            fallback_addr = ipaddress.ip_address(fallback)
        except Exception:
            return True
        return not fallback_addr.is_private

    def sdp_offer_is_hold(self, body):
        audio_section = False
        session_connection = ""
        audio_connection = ""
        audio_port = None
        audio_direction = ""
        for raw_line in body.splitlines():
            line = raw_line.strip().lower()
            if line.startswith("c=in ip4 "):
                if audio_section:
                    audio_connection = line[9:].strip()
                else:
                    session_connection = line[9:].strip()
            elif line.startswith("m="):
                audio_section = line.startswith("m=audio ")
                if audio_section:
                    parts = line.split()
                    if len(parts) >= 2:
                        try:
                            audio_port = int(parts[1])
                        except:
                            audio_port = None
            elif audio_section and line in ("a=sendonly", "a=inactive"):
                audio_direction = line[2:]
            elif not audio_section and line in ("a=sendonly", "a=inactive") and not audio_direction:
                audio_direction = line[2:]
        connection = audio_connection or session_connection
        return audio_port == 0 or connection == "0.0.0.0" or audio_direction in ("sendonly", "inactive")

    def set_session_media_target(self, session, remote_media_ip, remote_media_port):
        if hasattr(session, "target_ip"):
            session.target_ip = remote_media_ip
        if hasattr(session, "target_port"):
            session.target_port = remote_media_port
        if hasattr(session, "remote_ip"):
            session.remote_ip = remote_media_ip
        if hasattr(session, "remote_port"):
            session.remote_port = remote_media_port

    def set_session_rtp_paused(self, session, paused):
        try:
            session.rtp_paused = bool(paused)
        except Exception:
            pass

    def set_session_rtp_latching(self, session, enabled):
        try:
            session.rtp_latching_enabled = bool(enabled)
        except Exception:
            pass

    def set_session_codec(self, session, codec_name, payload_type=None):
        codec = normalize_sip_codec_name(codec_name) or "PCMU"
        try:
            session.codec_name = codec
            codec_info = dict(SIP_CODEC_PAYLOADS[codec])
            try:
                negotiated_payload_type = int(payload_type)
            except (TypeError, ValueError):
                negotiated_payload_type = int(codec_info["payload_type"])
            if not 0 <= negotiated_payload_type <= 127:
                negotiated_payload_type = int(codec_info["payload_type"])
            codec_info["payload_type"] = negotiated_payload_type
            if codec == "OPUS":
                codec_info["samples_per_frame"] = 960
            if codec == "G722":
                codec_info["sample_rate_wire"] = 16000
            session.codec_info = {
                "payload_type": int(codec_info["payload_type"]),
                "samples_per_frame": int(codec_info["samples_per_frame"]),
                "sample_rate_wire": int(codec_info.get("sample_rate_wire", codec_info["samples_per_frame"])),
            }
            sip_debug(
                f"session codec set session={session.__class__.__name__} codec={codec} "
                f"payload_type={session.codec_info['payload_type']} samples_per_frame={session.codec_info['samples_per_frame']}"
            )
        except Exception:
            pass

    def prepare_inbound_session(self, session):
        if session is None or hasattr(session, "signal"):
            return
        try:
            if hasattr(session, "initial_silence_frames"):
                session.initial_silence_frames = max(int(getattr(session, "initial_silence_frames", 0) or 0), 6)
        except Exception:
            pass

    def prime_inbound_media_path(self, call, frames=6):
        if not call or call.get("media_path_primed"):
            return 0
        session = call.get("session")
        sock = self.session_media_socket(session)
        if sock is None:
            return 0
        target_ip = (
            getattr(session, "target_ip", "")
            or getattr(session, "remote_ip", "")
            or call.get("remote_media_ip")
        )
        target_port = safe_int(
            getattr(session, "target_port", 0)
            or getattr(session, "remote_port", 0)
            or call.get("remote_media_port"),
            0,
        )
        if not target_ip or target_port <= 0:
            return 0
        try:
            frames = max(0, int(frames))
        except Exception:
            frames = 0
        sequence = random.randrange(0, 65536)
        timestamp = random.randrange(0, 4294967296)
        ssrc = random.randrange(0, 4294967296)
        silence = b"\xff" * 160
        sent = 0
        codec_name = normalize_sip_codec_name(getattr(session, "codec_name", "PCMU")) or "PCMU"
        codec_info = dict(getattr(session, "codec_info", {}) or SIP_CODEC_PAYLOADS[codec_name])
        payload_type = int(codec_info.get("payload_type", SIP_CODEC_PAYLOADS[codec_name]["payload_type"]))
        samples_per_frame = int(codec_info.get("samples_per_frame", SIP_CODEC_PAYLOADS[codec_name]["samples_per_frame"]))
        encoder_state = None
        try:
            for _ in range(frames):
                payload, encoder_state = self.encode_sip_rtp_payload(
                    codec_name,
                    silence,
                    encoder_state=encoder_state,
                )
                if not payload:
                    continue
                packet = struct.pack("!BBHII", 0x80, payload_type & 0x7F, sequence, timestamp, ssrc) + payload
                try:
                    sock.sendto(packet, (target_ip, target_port))
                except Exception as exc:
                    sip_debug(
                        f"inbound media prime send failed call={call.get('call_id', '')} "
                        f"local={sip_sockname(sock)} remote={target_ip}:{target_port} "
                        f"error={exc.__class__.__name__}: {exc}"
                    )
                    break
                sent += 1
                sequence = (sequence + 1) & 0xFFFF
                timestamp = (timestamp + samples_per_frame) & 0xFFFFFFFF
        finally:
            close_encoder = getattr(encoder_state, "close", None)
            if callable(close_encoder):
                close_encoder()
        if sent:
            call["media_path_primed"] = True
            sip_debug(
                f"inbound media prime call={call.get('call_id', '')} packets={sent} "
                f"local={sip_sockname(sock)} remote={target_ip}:{target_port}"
            )
        return sent

    def activate_call_media(self, call, run_on_start=True):
        if not call:
            return
        session = call.get("session")
        if session is None:
            return
        self.prepare_inbound_session(session)
        self.set_session_codec(
            session,
            call.get("codec") or "PCMU",
            call.get("codec_payload_type"),
        )
        if not call.get("started"):
            call["started"] = True
            sip_debug(
                f"inbound media start call={call.get('call_id', '')} session={session.__class__.__name__} "
                f"local={sip_sockname(self.session_media_socket(session))} "
                f"remote={getattr(session, 'remote_ip', getattr(session, 'target_ip', ''))}:"
                f"{getattr(session, 'remote_port', getattr(session, 'target_port', ''))} "
                f"latching={bool(getattr(session, 'rtp_latching_enabled', False))}"
            )
            starter = getattr(session, "start", None)
            if callable(starter):
                starter()
        if run_on_start and call.get("on_start") and not call.get("on_start_ran"):
            try:
                call["on_start"]()
            except Exception as e:
                print_developer_log(f"Error in trigger on_start: {e}")
            call["on_start_ran"] = True

    def schedule_finish_call(self, call_id, delay=0.2):
        def worker():
            time.sleep(delay)
            self.finish_call(call_id)
        threading.Thread(target=worker, daemon=True).start()

    def build_response(self, headers, status, body="", content_type="application/sdp", local_ip=None, local_port=None, transport="udp", call_tag=None, extra_headers=None, is_register=False):
        vias = self.get_all(headers, "Via")
        from_h = self.get_first(headers, "From")
        to_h = self.get_first(headers, "To")
        call_id = self.get_first(headers, "Call-ID")
        cseq = self.get_first(headers, "CSeq")
        record_routes = self.get_all(headers, "Record-Route")

        if to_h and "tag=" not in to_h.lower():
            tag = call_tag if call_tag else uuid.uuid4().hex[:10]
            to_h = to_h + ";tag=" + tag
        lines = ["SIP/2.0 " + status]
        for via in vias:
            lines.append("Via: " + via)
        if from_h:
            lines.append("From: " + from_h)
        if to_h:
            lines.append("To: " + to_h)
        if call_id:
            lines.append("Call-ID: " + call_id)
        if cseq:
            lines.append("CSeq: " + cseq)
        for rr in record_routes:
            lines.append("Record-Route: " + rr)
        contact_port = safe_int(local_port, self.active_port or 5060)
        if local_ip and not is_register:
            lines.append(f"Contact: <sip:OpenPagingServer@{local_ip}:{contact_port};{self.sip_contact_transport_param(transport)}>")
        if extra_headers:
            for header in extra_headers:
                lines.append(header)
        lines.append("Server: OpenPagingServer")
        lines.append("Allow: INVITE, ACK, CANCEL, OPTIONS, BYE, REGISTER, INFO, SUBSCRIBE, NOTIFY")
        if body:
            lines.append("Content-Type: " + content_type)
            lines.append("Content-Length: " + str(len(body.encode("utf-8"))))
            return "\r\n".join(lines) + "\r\n\r\n" + body
        lines.append("Content-Length: 0")
        return "\r\n".join(lines) + "\r\n\r\n"

    def sip_contact_transport_param(self, transport):
        token = str(transport or "udp").strip().lower()
        if token in {"tcp", "tls"}:
            return f"transport={token};alias"
        return f"transport={token}"

    def sip_via_params(self, transport):
        token = str(transport or "udp").strip().lower()
        if token in {"tcp", "tls"}:
            return ";rport;alias"
        return ";rport"

    def build_503(self, headers, local_ip=None, local_port=None, transport="udp", call_tag=None, reason_text="SIP congestion"):
        return self.build_response(
            headers,
            "503 Service Unavailable",
            local_ip=local_ip,
            local_port=local_port,
            transport=transport,
            call_tag=call_tag,
            extra_headers=[f'Reason: SIP ;cause=503 ;text="{reason_text}"']
        )

    def play_trigger_failure_tone(self, session, exc):
        tone = "busy" if "busy" in str(exc).lower() else "reorder"
        player = getattr(session, "play_progress_tone", None)
        if callable(player):
            player(tone=tone, duration=4.0)

    def run_trigger_preflight(self, session, play_failure_tone=False):
        preflight = getattr(session, "preflight", None)
        if callable(preflight):
            try:
                preflight()
                if getattr(session, "setup_failed", False):
                    raise SipCongestionError("SIP congestion")
            except Exception as exc:
                if play_failure_tone:
                    self.play_trigger_failure_tone(session, exc)
                raise

    def caller_id_from_headers(self, headers):
        from_header = self.get_first(headers, "From") or self.get_first(headers, "f")
        if not from_header:
            return ""
        match = re.search(r'sip:([^@;>]+)', from_header, re.IGNORECASE)
        if match:
            return urllib.parse.unquote(match.group(1))
        match = re.search(r'"([^"]+)"', from_header)
        if match:
            return match.group(1)
        return from_header.split(";", 1)[0].strip()

    def caller_identity_from_headers(self, headers):
        from_header = self.get_first(headers, "From") or self.get_first(headers, "f")
        asserted_header = self.get_first(headers, "P-Asserted-Identity")
        remote_party_header = self.get_first(headers, "Remote-Party-ID")

        def identity_from_header(value):
            raw = str(value or "").strip()
            if not raw:
                return {"cnam": "", "cid": ""}
            quoted_name = re.search(r'"((?:\\.|[^"\\])*)"', raw)
            if quoted_name:
                cnam = re.sub(r'\\(.)', r'\1', quoted_name.group(1)).strip()
            else:
                cnam = raw.split("<", 1)[0].strip().strip('"') if "<" in raw else ""
            cid = self.request_user_from_uri(self.sip_uri_from_header(raw))
            return {"cnam": cnam, "cid": cid}

        from_identity = identity_from_header(from_header)
        asserted_identity = identity_from_header(asserted_header)
        remote_party_identity = identity_from_header(remote_party_header)
        cid = (
            asserted_identity.get("cid")
            or remote_party_identity.get("cid")
            or from_identity.get("cid")
            or self.caller_id_from_headers(headers)
        )
        cnam = (
            from_identity.get("cnam")
            or asserted_identity.get("cnam")
            or remote_party_identity.get("cnam")
            or cid
            or "Unknown"
        )
        cid = cid or cnam or "Unknown"
        return {
            "raw": from_header or asserted_header or remote_party_header,
            "cnam": cnam,
            "cid": cid,
        }

    def transparent_caller_identity(self, headers):
        from_user = self.request_user_from_uri(self.get_first(headers, "From")).lower()
        privacy = set(re.split(r"[;,\s]+", self.get_first(headers, "Privacy").lower()))
        legacy_privacy = re.search(r";\s*privacy\s*=\s*([^;>,\s]+)", self.get_first(headers, "Remote-Party-ID"), re.I)
        if (
            from_user in {"anonymous", "restricted", "private", "unavailable"}
            or privacy.intersection({"id", "user", "header"})
            or (legacy_privacy and legacy_privacy.group(1).lower() in {"full", "uri", "name"})
        ):
            return {"number": "", "name": "Anonymous", "private": True}
        original = self.caller_identity_from_headers(headers)
        number = transparent.dial_string(original["cid"]) or transparent.dial_string(from_user)
        name = original["cnam"] if number and original["cnam"] not in {number, "Unknown"} else ""
        name = "".join(char for char in name if char.isprintable())[:100]
        return {"number": number, "name": name, "private": False}

    def sip_codec_preferences(self):
        now = time.monotonic()
        cached = getattr(self, "_codec_prefs_cache", None)
        if cached and now - cached[0] < 10.0:
            return list(cached[1])
        try:
            order_raw = self.read_setting("sip_codecs_order")
            enabled_raw = self.read_setting("sip_codecs_enabled")
        except Exception:
            order_raw = enabled_raw = ""
        order = parse_sip_codec_order_setting(order_raw or "")
        enabled = parse_sip_enabled_codecs_setting(enabled_raw or "")
        preferred = [codec for codec in order if codec in enabled] or ["PCMU"]
        self._codec_prefs_cache = (now, list(preferred))
        sip_debug(
            f"codec preferences source=systemsettings order_raw={order_raw!r} enabled_raw={enabled_raw!r} "
            f"order={order} enabled={sorted(enabled)} preferred={preferred}"
        )
        return preferred

    def negotiate_sip_codec(self, offered_codecs, preferred_codecs=None):
        offered = []
        seen = set()
        for codec in offered_codecs or []:
            normalized = normalize_sip_codec_name(codec)
            if normalized and normalized not in seen:
                offered.append(normalized)
                seen.add(normalized)
        if not offered:
            sip_debug("codec negotiate offered=[] selected=PCMU reason=no_offered_codecs")
            return "PCMU"
        preferred = list(preferred_codecs) if preferred_codecs is not None else self.sip_codec_preferences()
        for codec in preferred:
            if codec in seen:
                sip_debug(f"codec negotiate offered={offered} preferred={preferred} selected={codec}")
                return codec
        selected = "PCMU" if "PCMU" in seen else offered[0]
        sip_debug(
            f"codec negotiate offered={offered} preferred={preferred} selected={selected} reason=no_preferred_match"
        )
        return selected

    def platform_specific_optimizations_enabled(self):
        try:
            value = str(self.read_setting("enable_platform_specific_optimizations") or "1").strip().lower()
        except Exception:
            value = "1"
        return value not in {"", "0", "false", "no", "off"}

    def cisco_cucm_headers(self, headers):
        for header_name in ("User-Agent", "Server"):
            value = str(self.get_first(headers, header_name) or "").strip()
            if value.lower().startswith("cisco-cucm"):
                return True
        return False

    def cisco_cucm_response(self, response):
        headers = (response or {}).get("headers") or {}
        if not isinstance(headers, dict):
            return self.cisco_cucm_headers(headers)
        return any(
            self.cisco_cucm_agent(headers.get(header_name))
            for header_name in ("user-agent", "server")
        )

    def cisco_cucm_agent(self, value):
        candidate = " ".join(str(value or "").split()).strip().strip("'\"")
        if candidate.lower().startswith("cisco-cucm"):
            return candidate
        for quoted in re.findall(r"['\"]([^'\"]+)['\"]", candidate):
            if quoted.strip().lower().startswith("cisco-cucm"):
                return quoted.strip()
        return ""

    def cucm_intercept_codecs(self):
        return ["PCMU"]

    def build_invite_sdp(
        self,
        local_ip,
        local_port,
        disable_video=False,
        direction="sendrecv",
        codec_names=None,
        payload_type_overrides=None,
        sdp_version=1,
        video_media=None,
        offer_body="",
        telephone_event_payload=101,
    ):
        preferred_codecs = []
        if codec_names is None:
            preferred_codecs = self.sip_codec_preferences()
        else:
            for codec in codec_names:
                normalized = normalize_sip_codec_name(codec)
                if normalized and normalized not in preferred_codecs:
                    preferred_codecs.append(normalized)
            if not preferred_codecs:
                preferred_codecs = self.sip_codec_preferences()
        payloads = []
        rtpmap_lines = []
        payload_type_overrides = dict(payload_type_overrides or {})
        for codec in preferred_codecs:
            info = SIP_CODEC_PAYLOADS.get(codec)
            if not info:
                continue
            try:
                payload_type = int(payload_type_overrides.get(codec, info["payload_type"]))
            except (TypeError, ValueError):
                payload_type = int(info["payload_type"])
            if not 0 <= payload_type <= 127:
                payload_type = int(info["payload_type"])
            payloads.append(str(payload_type))
            rtpmap_lines.append(f"a=rtpmap:{payload_type} {info['rtpmap']}\r\n")
            if codec == "OPUS":
                rtpmap_lines.append(f"a=fmtp:{payload_type} minptime=20;useinbandfec=0;stereo=0;sprop-stereo=0\r\n")
            elif info.get("fmtp"):
                rtpmap_lines.append(f"a=fmtp:{payload_type} {info['fmtp']}\r\n")
        if not payloads:
            payloads = ["0"]
            rtpmap_lines = ["a=rtpmap:0 PCMU/8000\r\n"]
        if telephone_event_payload is not None:
            payloads.append(str(telephone_event_payload))
            rtpmap_lines.extend((
                f"a=rtpmap:{telephone_event_payload} telephone-event/8000\r\n",
                f"a=fmtp:{telephone_event_payload} 0-15\r\n",
            ))
        sdp = (
            "v=0\r\n"
            + f"o=OpenPagingServer 1 {sdp_version} IN IP4 {local_ip}\r\n"
            + "s=OpenPagingServer\r\n"
            + f"c=IN IP4 {local_ip}\r\n"
            + "t=0 0\r\n"
            + f"m=audio {local_port} RTP/AVP {' '.join(payloads)}\r\n"
            + "".join(rtpmap_lines)
        )
        if direction:
            sdp += f"a={direction}\r\n"
        if video_media:
            sdp += video.sdp(video_media)
        elif disable_video:
            sdp += video.reject(offer_body) or "m=video 0 RTP/AVP 31\r\n"
        return sdp

    def encode_sip_rtp_payload(self, codec_name, payload, encoder_state=None):
        return encode_sip_rtp_payload(codec_name, payload, encoder_state=encoder_state)

    def client_transaction_key(self, call_id, cseq):
        return str(call_id or "").strip(), str(cseq or "").strip()

    def start_client_transaction(self, call_id, cseq):
        txn = SipClientTransaction()
        with self.outbound_lock:
            self.client_transactions[self.client_transaction_key(call_id, cseq)] = txn
        return txn

    def finish_client_transaction(self, call_id, cseq):
        with self.outbound_lock:
            self.client_transactions.pop(self.client_transaction_key(call_id, cseq), None)

    def queue_client_response(self, call_id, cseq, response):
        with self.outbound_lock:
            txn = self.client_transactions.get(self.client_transaction_key(call_id, cseq))
        if txn is not None:
            txn.put(response)
            return True
        return False

    def wait_for_final_response(self, txn, timeout):
        deadline = time.time() + max(0.1, float(timeout))
        responses = []
        while time.time() < deadline and not self.stop_event.is_set():
            remaining = max(0.05, deadline - time.time())
            try:
                response = txn.get(timeout=remaining)
            except queue.Empty:
                continue
            responses.append(response)
            status_code = safe_int(response.get("status_code"), 0)
            if status_code >= 200:
                return response, responses
        return None, responses

    def update_outbound_trunk_row(self, trunk_id, status, connected_server="", connected_transport=""):
        try:
            existing = self.table_columns("sip-trunks")
            assignments = []
            params = []
            if "status" in existing:
                assignments.append("`status`=%s")
                params.append(str(status or "").strip() or "Offline")
            if "connected_server" in existing:
                assignments.append("`connected_server`=%s")
                params.append(str(connected_server or "").strip())
            if "connected_transport" in existing:
                assignments.append("`connected_transport`=%s")
                params.append(str(connected_transport or "").strip())
            if not assignments:
                return
            conn = self.connect_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE `sip-trunks` SET {', '.join(assignments)} WHERE `id`=%s",
                        tuple(params + [trunk_id]),
                    )
            finally:
                conn.close()
        except Exception:
            pass

    def mark_all_outbound_trunks_status(self, status):
        try:
            existing = self.table_columns("sip-trunks")
            if "status" not in existing:
                return
            conn = self.connect_db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE `sip-trunks` SET `status`=%s "
                        "WHERE COALESCE(`servers_json`,'')<>'' OR `auth`='OUTBOUND' OR `trunk_type`='OUTBOUND_AUTH'",
                        (str(status or "").strip() or "Offline",),
                    )
            finally:
                conn.close()
        except Exception:
            pass

    def resolve_host_ips(self, host):
        wanted = str(host or "").strip()
        if not wanted:
            return set()
        results = set()
        try:
            for item in socket.getaddrinfo(wanted, None, socket.AF_INET, socket.SOCK_STREAM):
                if item and len(item) >= 5 and item[4]:
                    results.add(str(item[4][0]))
        except Exception:
            pass
        return results

    def close_outbound_state_connection(self, state):
        conn = state.get("conn")
        state["conn"] = None
        if conn is not None:
            self.tcp_buffers.pop(id(conn), None)
            try:
                conn.close()
            except Exception:
                pass

    def outbound_connection_reader(self, trunk_id, conn, remote_host, remote_port, transport="tcp"):
        try:
            while not self.stop_event.is_set():
                raw = self.tcp_message(conn)
                if raw is None:
                    continue
                if not raw:
                    break
                try:
                    peer_addr = (remote_host, remote_port)
                    try:
                        peer_host, peer_port = conn.getpeername()[:2]
                        peer_addr = (peer_host, peer_port)
                    except Exception:
                        pass
                    response = self.handle_packet(raw, peer_addr, None, True, conn=conn, client_trunk_id=trunk_id, transport=transport)
                    if response is not None:
                        conn.sendall(response)
                except Exception:
                    traceback.print_exc()
        finally:
            with self.outbound_lock:
                state = self.outbound_trunks.get(str(trunk_id))
                if state and state.get("conn") is conn:
                    state["conn"] = None
                    state["registered_until"] = 0.0
                    state["next_register_at"] = 0.0
                    state["active_route"] = None
                    state["trusted_ips"] = set()
                    state["route_aliases"] = set()
            self.tcp_buffers.pop(id(conn), None)
            try:
                conn.close()
            except Exception:
                pass

    def open_outbound_state_connection(self, state, route):
        transport = str(route.get("transport") or "udp").lower()
        host = str(route.get("host") or "").strip()
        port = safe_int(route.get("port"), 5061 if transport == "tls" else 5060)
        if transport not in {"tcp", "tls"}:
            return None
        raw_sock = socket.create_connection((host, port), timeout=4)
        raw_sock.settimeout(2.0)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if transport == "tls":
            context = ssl.create_default_context()
            conn = context.wrap_socket(raw_sock, server_hostname=host)
            conn.settimeout(2.0)
        else:
            conn = raw_sock
        state["conn"] = conn
        threading.Thread(
            target=self.outbound_connection_reader,
            args=(state["id"], conn, host, port, transport),
            daemon=True,
        ).start()
        return conn

    def notify_check_sync(self, username, event="check-sync"):
        if event not in ("check-sync", "resync"):
            raise ValueError("Invalid provisioning event")
        with self.lock:
            registration = self.registration_peers.get(username)
            if not registration or self.registrations.get(username, 0) <= time.time():
                raise ValueError("The phone is not registered.")
            route, state = registration
        transport = route["transport"]
        host, port = self.local_signaling_address(route, state)
        target = self.target_uri_for_number(username, route)
        local = f"sip:ops@{host}:{port}"
        branch = uuid.uuid4().hex
        lines = [
            f"NOTIFY {target} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {host}:{port};branch=z9hG4bK{branch}{self.sip_via_params(transport)}",
            f"From: <{local}>;tag={branch[:12]}", f"To: <{target}>",
            f"Contact: <{local};transport={transport}>", f"Call-ID: {branch}@{host}",
            "CSeq: 1 NOTIFY", "Max-Forwards: 70", f"Event: {event}",
            "Subscription-State: terminated;reason=noresource", "Content-Length: 0", "", "",
        ]
        self.send_trunk_payload(state, route, "\r\n".join(lines))

    def send_trunk_payload(self, state, route, payload):
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        transport = str(route.get("transport") or "udp").lower()
        host = str(route.get("host") or "").strip()
        port = safe_int(route.get("port"), 5061 if transport == "tls" else 5060)
        if transport in {"tcp", "tls"}:
            conn = state.get("conn")
            if conn is None:
                conn = self.open_outbound_state_connection(state, route)
            with state["send_lock"]:
                conn.sendall(data)
            return
        if self.udp_sock is None:
            tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                tmp.sendto(data, (host, port))
            finally:
                tmp.close()
            return
        self.udp_sock.sendto(data, (host, port))

    def route_header_uri(self, route):
        host = str(route.get("host") or "").strip()
        if not host:
            return ""
        transport = str(route.get("transport") or "udp").strip().lower()
        scheme = "sips" if transport == "tls" else "sip"
        default_port = 5061 if transport == "tls" else 5060
        port = safe_int(route.get("port"), default_port)
        transport_param = ""
        if transport in {"udp", "tcp"}:
            transport_param = f";transport={transport}"
        if transport == "tls":
            transport_param = ";transport=tls"
        return f"<{scheme}:{host}:{port};lr{transport_param}>"

    def initial_route_headers(self, route):
        if not route or not truthy_setting(route.get("is_outbound_proxy"), False):
            return []
        header_uri = self.route_header_uri(route)
        return [header_uri] if header_uri else []

    def build_register_request(self, trunk, route, cseq, expires, auth_header=None, state=None):
        username = str(trunk.get("username") or "").strip()
        domain = self.route_domain(route) or str(trunk.get("ipaddr") or "").strip()
        nat_mode = clean_nat_mode(trunk.get("outbound_nat"), "auto")
        local_ip, local_port = self.local_signaling_address(route, state=state, nat_mode=nat_mode)
        transport = str(route.get("transport") or "udp").lower()
        branch = uuid.uuid4().hex[:10]
        call_id = str(trunk.get("register_call_id") or uuid.uuid4().hex)
        trunk["register_call_id"] = call_id
        lines = [
            f"REGISTER sip:{domain} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {local_ip}:{local_port};branch=z9hG4bK{branch}{self.sip_via_params(transport)}",
            f"From: <sip:{username}@{domain}>;tag={trunk.get('register_tag') or uuid.uuid4().hex[:10]}",
            f"To: <sip:{username}@{domain}>",
            f"Call-ID: {call_id}",
            f"CSeq: {int(cseq)} REGISTER",
            "Max-Forwards: 70",
            f"Contact: <sip:{username}@{local_ip}:{local_port};{self.sip_contact_transport_param(transport)}>",
            f"Expires: {int(expires)}",
            "User-Agent: OpenPagingServer",
        ]
        for route_header in self.initial_route_headers(route):
            lines.append(f"Route: {route_header}")
        if auth_header:
            lines.append(auth_header)
        lines.append("Content-Length: 0")
        return "\r\n".join(lines) + "\r\n\r\n", call_id, f"{int(cseq)} REGISTER"

    def build_digest_header(self, challenge_header, username, password, method, uri, proxy=False):
        scheme, attrs = parse_authenticate_header(challenge_header)
        if scheme.lower() != "digest":
            return None
        realm = attrs.get("realm") or ""
        nonce = attrs.get("nonce") or ""
        qop_options = attrs.get("qop") or ""
        qop = ""
        if qop_options:
            options = [item.strip() for item in qop_options.split(",") if item.strip()]
            qop = "auth" if "auth" in options else options[0]
        nc = "00000001"
        cnonce = uuid.uuid4().hex[:16]
        response = digest_response(username, password, realm, nonce, method, uri, qop=qop or None, nc=nc if qop else None, cnonce=cnonce if qop else None)
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
            "algorithm=MD5",
        ]
        if attrs.get("opaque"):
            parts.append(f'opaque="{attrs.get("opaque")}"')
        if qop:
            parts.extend([f"qop={qop}", f"nc={nc}", f'cnonce="{cnonce}"'])
        header_name = "Proxy-Authorization" if proxy else "Authorization"
        return f"{header_name}: Digest " + ", ".join(parts)

    def outbound_status_text(self, state, detail=""):
        prefix = str(state or "").strip() or "Offline"
        detail = str(detail or "").strip()
        return f"{prefix} ({detail})" if detail else prefix

    def outbound_response_detail(self, response, default="Registration failed"):
        status_text = str((response or {}).get("status_text") or "").strip()
        if status_text:
            parts = status_text.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                status_text = parts[1].strip()
            if status_text:
                return status_text
        return str(default or "Registration failed").strip()

    def outbound_exception_status(self, exc):
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return self.outbound_status_text("Offline", "Connection timeout")
        detail = str(exc or "").strip()
        lowered = detail.lower()
        if isinstance(exc, ConnectionRefusedError) or "connection refused" in lowered or "actively refused" in lowered or "10061" in lowered:
            return self.outbound_status_text("Offline", "Connection refused")
        if "timed out" in lowered or "timeout" in lowered:
            return self.outbound_status_text("Offline", "Connection timeout")
        if "service unavailable" in lowered:
            return self.outbound_status_text("Error", "Service Unavailable")
        if detail:
            return self.outbound_status_text("Offline", detail)
        return self.outbound_status_text("Offline")

    def response_server_agent(self, response):
        headers = (response or {}).get("headers") or {}
        if isinstance(headers, dict):
            agent = str(headers.get("server") or headers.get("user-agent") or "").strip()
        else:
            agent = self.get_first(headers, "Server") or self.get_first(headers, "User-Agent") or ""
        agent = " ".join(str(agent or "").split()).strip().strip("'\"")
        return agent if agent and agent.lower() != "unknown" else ""

    def outbound_connected_server_label(self, index, route, response=None):
        label = f"Server {index}: {route.get('host')}:{route.get('port')}"
        agent = self.response_server_agent(response)
        if agent:
            label = f'{label} "{agent}"'
        return label[:255]

    def perform_register_attempt(self, state, route, expires):
        trunk = state["trunk"]
        state["register_cseq"] = safe_int(state.get("register_cseq"), 0) + 1
        request, call_id, cseq = self.build_register_request(trunk, route, state["register_cseq"], expires, state=state)
        txn = self.start_client_transaction(call_id, cseq)
        try:
            self.send_trunk_payload(state, route, request)
            response, _responses = self.wait_for_final_response(txn, 8.0)
        finally:
            self.finish_client_transaction(call_id, cseq)
        if response is None:
            return None, self.outbound_status_text("Offline", "Connection timeout"), "network"
        self.learn_signaling_mapping_from_response(response, state=state)
        status_code = safe_int(response.get("status_code"), 0)
        if status_code in {401, 407}:
            header_name = "Proxy-Authenticate" if status_code == 407 else "WWW-Authenticate"
            challenge = response.get("headers", {}).get(header_name.lower()) or ""
            auth_header = self.build_digest_header(
                challenge,
                str(trunk.get("username") or "").strip(),
                str(trunk.get("password") or "").strip(),
                "REGISTER",
                f"sip:{route.get('host')}",
                proxy=status_code == 407,
            )
            if not auth_header:
                return None, self.outbound_status_text("Error", "Unauthorized"), "auth"
            state["register_cseq"] += 1
            request, call_id, cseq = self.build_register_request(trunk, route, state["register_cseq"], expires, auth_header=auth_header, state=state)
            txn = self.start_client_transaction(call_id, cseq)
            try:
                self.send_trunk_payload(state, route, request)
                response, _responses = self.wait_for_final_response(txn, 8.0)
            finally:
                self.finish_client_transaction(call_id, cseq)
            if response is None:
                return None, self.outbound_status_text("Offline", "Connection timeout"), "network"
            self.learn_signaling_mapping_from_response(response, state=state)
            status_code = safe_int(response.get("status_code"), 0)
        if status_code == 200:
            return response, "", ""
        if status_code in {401, 403, 407}:
            return None, self.outbound_status_text("Error", "Unauthorized"), "auth"
        if status_code == 404:
            return None, self.outbound_status_text("Error", "Account not found"), "account"
        if status_code == 503:
            return None, self.outbound_status_text("Error", "Service Unavailable"), "service"
        return None, self.outbound_status_text("Error", self.outbound_response_detail(response, f"Registration failed ({status_code or 'no response'})")), "other"

    def deregister_outbound_state(self, state, deleting=False):
        route = state.get("active_route")
        if route:
            try:
                self.perform_register_attempt(state, route, 0)
            except Exception:
                pass
        self.close_outbound_state_connection(state)
        if not deleting:
            self.update_outbound_trunk_row(state["id"], "Offline", "", "")

    def maintain_outbound_trunks(self):
        rows = self.fetch_outbound_trunks()
        wanted = {str(row.get("id")): row for row in rows}
        removed_states = []
        reset_states = []
        with self.outbound_lock:
            for trunk_id in list(self.outbound_trunks.keys()):
                if trunk_id not in wanted:
                    removed_states.append(self.outbound_trunks.pop(trunk_id))
            for trunk_id, row in wanted.items():
                state = self.outbound_trunks.get(trunk_id)
                config_sig = self.outbound_trunk_config_signature(row)
                if state is None:
                    state = {
                        "id": row.get("id"),
                        "trunk": row,
                        "config_sig": config_sig,
                        "register_cseq": 0,
                        "registered_until": 0.0,
                        "next_register_at": 0.0,
                        "auth_failure_count": 0,
                        "active_route": None,
                        "trusted_ips": set(),
                        "route_aliases": set(),
                        "conn": None,
                        "send_lock": threading.Lock(),
                        "public_signaling_ip": "",
                        "public_signaling_port": 0,
                        "cucm_narrowband": False,
                    }
                    self.outbound_trunks[trunk_id] = state
                else:
                    state["trunk"] = row
                    if state.get("config_sig") != config_sig:
                        state["pending_config_sig"] = config_sig
                        reset_states.append(state)
        for state in removed_states:
            self.deregister_outbound_state(state, deleting=True)
        for state in reset_states:
            self.deregister_outbound_state(state, deleting=False)
            with self.outbound_lock:
                current = self.outbound_trunks.get(str(state.get("id")))
                if current is state:
                    state["config_sig"] = state.pop("pending_config_sig", state.get("config_sig"))
                    state["registered_until"] = 0.0
                    state["next_register_at"] = 0.0
                    state["auth_failure_count"] = 0
                    state["active_route"] = None
                    state["trusted_ips"] = set()
                    state["route_aliases"] = set()
                    state["cucm_narrowband"] = False
        now = time.time()
        for state in list(self.outbound_trunks.values()):
            if state.get("next_register_at", 0.0) > now:
                continue
            if not (state.get("trunk") or {}).get("servers"):
                state["registered_until"] = 0.0
                state["next_register_at"] = time.time() + OUTBOUND_TRUNK_REGISTER_INTERVAL
                state["active_route"] = None
                state["trusted_ips"] = set()
                state["route_aliases"] = set()
                state["cucm_narrowband"] = False
                self.update_outbound_trunk_row(state["id"], self.outbound_status_text("Error", "No SIP server configured"), "", "")
                continue
            error_text = self.outbound_status_text("Offline")
            auth_failed = False
            connected = False
            for index, server_row in enumerate(state["trunk"].get("servers") or [], start=1):
                for route in self.resolve_trunk_server_routes(server_row):
                    try:
                        if route.get("transport") in {"tcp", "tls"} and state.get("conn") is None:
                            self.open_outbound_state_connection(state, route)
                        response, error_text, failure_type = self.perform_register_attempt(state, route, server_row.get("expires") or 300)
                        if response is None:
                            if failure_type == "auth":
                                auth_failed = True
                            self.close_outbound_state_connection(state)
                            continue
                        state["registered_until"] = time.time() + max(60, safe_int(server_row.get("expires"), 300))
                        state["next_register_at"] = time.time() + OUTBOUND_TRUNK_REGISTER_INTERVAL
                        state["auth_failure_count"] = 0
                        state["active_route"] = dict(route)
                        state["server_index"] = index
                        state["server_agent"] = self.response_server_agent(response)
                        state["cucm_narrowband"] = self.platform_specific_optimizations_enabled() and self.cisco_cucm_response(response)
                        alias_values = {
                            str(route.get("host") or "").strip(),
                            str(route.get("domain") or "").strip(),
                            str(server_row.get("server") or "").strip(),
                            str(server_row.get("outbound_proxy") or "").strip(),
                        }
                        route_ips = self.resolve_host_ips(route.get("host"))
                        domain_ips = self.resolve_host_ips(server_row.get("server"))
                        proxy_ips = self.resolve_host_ips(server_row.get("outbound_proxy"))
                        state["trusted_ips"] = set(route_ips) | set(domain_ips) | set(proxy_ips)
                        state["route_aliases"] = {value for value in alias_values if value} | state["trusted_ips"]
                        self.remember_outbound_state_targets(
                            state,
                            response.get("source_ip"),
                            [response.get("headers", {}).get("contact", "")] + list(response.get("record_routes") or []),
                        )
                        self.update_outbound_trunk_row(
                            state["id"],
                            "Online",
                            self.outbound_connected_server_label(index, route, response=response),
                            str(route.get("transport") or "udp").upper(),
                        )
                        connected = True
                        break
                    except Exception as exc:
                        self.close_outbound_state_connection(state)
                        error_text = self.outbound_exception_status(exc)
                        continue
                if connected:
                    break
            if not connected:
                state["registered_until"] = 0.0
                state["active_route"] = None
                state["server_agent"] = ""
                state["cucm_narrowband"] = False
                state["trusted_ips"] = set()
                state["route_aliases"] = set()
                backoff_failures = safe_int(state.get("auth_failure_count"), 0)
                if auth_failed or backoff_failures > 0:
                    state["auth_failure_count"] = min(backoff_failures + 1, OUTBOUND_TRUNK_AUTH_RETRY_MAX // OUTBOUND_TRUNK_AUTH_RETRY_STEP)
                    state["next_register_at"] = time.time() + min(
                        OUTBOUND_TRUNK_AUTH_RETRY_MAX,
                        state["auth_failure_count"] * OUTBOUND_TRUNK_AUTH_RETRY_STEP,
                    )
                else:
                    state["auth_failure_count"] = 0
                    state["next_register_at"] = time.time() + OUTBOUND_TRUNK_REGISTER_INTERVAL
                self.update_outbound_trunk_row(state["id"], error_text or self.outbound_status_text("Offline"), "", "")

    def outbound_source_is_trusted(self, ipaddr):
        wanted = str(ipaddr or "").strip()
        if not wanted:
            return False
        with self.outbound_lock:
            states = list(self.outbound_trunks.values())
        for state in states:
            if wanted in (state.get("trusted_ips") or set()):
                return True
        return False

    def shutdown_outbound_trunks(self):
        with self.outbound_lock:
            states = list(self.outbound_trunks.values())
            self.outbound_trunks.clear()
        for state in states:
            try:
                self.deregister_outbound_state(state, deleting=False)
            except Exception:
                pass

    def target_uri_for_number(self, number, route):
        raw = str(number or "").strip()
        if raw.lower().startswith("sip:"):
            return raw
        host = self.route_domain(route)
        if "@" in raw:
            return f"sip:{raw}"
        user = urllib.parse.quote(raw, safe="+*")
        return f"sip:{user}@{host}" if host else f"sip:{user}"

    def caller_display_name(self, value):
        text = str(value or "").strip().replace('"', "")
        return text[:100]

    def send_outbound_message(self, trunk_id, destination, message, *, markdown=False, sender=""):
        trunk = self.fetch_trunk_row(trunk_id)
        if not trunk:
            raise SipOutboundRouteError("SIP trunk not found")
        route, state = self.choose_outbound_route(trunk)
        if not route:
            raise SipOutboundRouteError("No reachable SIP server is configured for this trunk")
        target = destination if destination.lower().startswith("sips:") else self.target_uri_for_number(destination, route)
        self.send_sip_content(trunk, route, state, target, message, markdown=markdown, sender=sender)

    def send_contact_visual(self, contact, message, *, sender="", event=""):
        target = str(contact.get("uri") or "")
        if not re.fullmatch(r"sips?:[^\s<>\x00-\x1f]+", target, re.I):
            raise SipOutboundRouteError("Invalid SIP contact")
        secure = target.lower().startswith("sips:")
        host, port, transport = self.parse_sip_target(target, fallback_port=5061 if secure else 5060,
                                                       fallback_transport="tls" if secure else "udp")
        try:
            address = ipaddress.ip_address(host or "")
        except ValueError as exc:
            raise SipOutboundRouteError("Invalid SIP contact address") from exc
        if transport not in {"udp", "tcp", "tls"} or not 0 < port < 65536 or address.is_loopback or address.is_unspecified or address.is_multicast:
            raise SipOutboundRouteError("Unsupported SIP contact address")
        trunk = {"username": contact.get("device"), "password": contact.get("password"), "outbound_nat": "off"}
        route = {"host": host, "port": port, "transport": transport}
        self.send_sip_content(trunk, route, None, target, message, sender=sender, event=event)

    def send_sip_content(self, trunk, route, state, target, message, *, markdown=False, sender="", event=""):
        if event and not re.fullmatch(r"[A-Za-z0-9_-]+", event):
            raise SipOutboundRouteError("Invalid SIP event")
        method = "NOTIFY" if event else "MESSAGE"
        transport = route["transport"]
        temporary = state is None
        if temporary:
            state = {"id": str(trunk.get("id") or ""), "conn": None, "send_lock": threading.Lock()}
        try:
            if transport in {"tcp", "tls"} and state.get("conn") is None:
                self.open_outbound_state_connection(state, route)
            host, port = self.local_signaling_address(route, state, nat_mode=trunk.get("outbound_nat"))
            username = str(trunk.get("username") or "").strip()
            from_user = str(sender or trunk.get("callerid_number") or username or "openpagingserver")
            domain = host if event or sender else self.route_domain(route)
            if ":" in domain and not domain.startswith("["):
                domain = f"[{domain}]"
            from_uri = f"sip:{urllib.parse.quote(from_user, safe='+*')}@{domain}"
            display = self.caller_display_name(" ".join(str(sender or "").splitlines())).replace("\\", "")
            from_value = f'"{display}" <{from_uri}>' if display else f"<{from_uri}>"
            call_id = f"{uuid.uuid4().hex}@{host}"
            tag = uuid.uuid4().hex[:12]
            content_type = "application/xml" if event else "text/markdown" if markdown else "text/plain"
            content_length = len(message.encode("utf-8"))
            auth_header = None
            for sequence in (1, 2):
                branch = uuid.uuid4().hex
                cseq = f"{sequence} {method}"
                lines = [
                    f"{method} {target} SIP/2.0",
                    f"Via: SIP/2.0/{transport.upper()} {host}:{port};branch=z9hG4bK{branch}{self.sip_via_params(transport)}",
                    "Max-Forwards: 70",
                    f"From: {from_value};tag={tag}",
                    f"To: <{target}>",
                    f"Call-ID: {call_id}",
                    f"CSeq: {cseq}",
                    "User-Agent: OpenPagingServer",
                    *(f"Route: {value}" for value in self.initial_route_headers(route)),
                ]
                if event:
                    lines.extend((f"Event: {event}", "Subscription-State: active", f"Contact: <{from_uri}>"))
                if auth_header:
                    lines.append(auth_header)
                lines.extend((f"Content-Type: {content_type}; charset=UTF-8", f"Content-Length: {content_length}", "", message))
                txn = self.start_client_transaction(call_id, cseq)
                try:
                    self.send_trunk_payload(state, route, "\r\n".join(lines))
                    response, _ = self.wait_for_final_response(txn, 3.0 if event else 8.0)
                finally:
                    self.finish_client_transaction(call_id, cseq)
                if response is None:
                    raise SipOutboundRouteError(f"SIP {method} timed out")
                status = safe_int(response.get("status_code"), 0)
                if 200 <= status < 300:
                    return
                if sequence == 1 and username and status in (401, 407):
                    proxy = status == 407
                    header = "proxy-authenticate" if proxy else "www-authenticate"
                    auth_header = self.build_digest_header(
                        response.get("headers", {}).get(header, ""), username,
                        str(trunk.get("password") or "").strip(), method, target, proxy=proxy,
                    )
                    if auth_header:
                        continue
                raise SipOutboundRouteError(f"SIP {method} failed ({status})")
        finally:
            if temporary:
                self.close_outbound_state_connection(state)

    def build_outbound_invite(self, call, trunk, route, auth_header=None, extra_headers=None):
        number = str(call.number or "").strip()
        route_transport = str(route.get("transport") or "udp").lower()
        route_host = self.route_domain(route)
        local_ip = call.local_sip_ip
        target_uri = self.target_uri_for_number(number, route)
        auth_username = str(trunk.get("username") or "").strip()
        from_user = str(trunk.get("caller_id_number") or trunk.get("callerid_number") or auth_username or "openpagingserver").strip()
        display_name = self.caller_display_name(trunk.get("caller_id_name") or trunk.get("callerid_name"))
        from_uri = f"sip:{from_user}@{route_host}" if route_host else f"sip:{from_user}"
        identity = getattr(call, "caller_identity", None)
        call.caller_identity_headers = []
        if identity is not None:
            number = identity["number"]
            display_name = identity["name"].replace("\\", "\\\\").replace('"', '\\"')
            if identity["private"] or not number:
                from_uri = "sip:anonymous@anonymous.invalid"
                display_name = "Anonymous"
                if identity["private"]:
                    call.caller_identity_headers.append("Privacy: id")
            else:
                from_uri = self.target_uri_for_number(number, route)
                asserted = f'"{display_name}" <{from_uri}>' if display_name else f"<{from_uri}>"
                call.caller_identity_headers.append(f"P-Asserted-Identity: {asserted}")
        from_h = f'"{display_name}" <{from_uri}>' if display_name else f"<{from_uri}>"
        to_h = f"<{target_uri}>"
        contact_user = auth_username or "openpagingserver"
        contact = f"<sip:{contact_user}@{local_ip}:{call.local_sip_port};{self.sip_contact_transport_param(route_transport)}>"
        call.request_uri = target_uri
        call.from_h = from_h + f";tag={call.local_tag}"
        call.to_h = call.invite_to_h = to_h
        call.invite_provisional = False
        call.invite_branch = uuid.uuid4().hex[:10]
        call.invite_route_headers = self.initial_route_headers(route)
        direct_offer = getattr(call, "direct_offer", None)
        video_offer = self.outbound_video_offer(call)
        if direct_offer:
            media_ip, media_port, payloads = direct_offer
            sdp = self.build_invite_sdp(media_ip, media_port, codec_names=payloads, payload_type_overrides=payloads, video_media=video_offer)
        else:
            sdp = self.build_invite_sdp(
                call.advertised_media_ip, call.advertised_media_port,
                codec_names=getattr(call, "codec_preferences", None), video_media=video_offer,
            )
        lines = [
            f"INVITE {target_uri} SIP/2.0",
            f"Via: SIP/2.0/{route_transport.upper()} {local_ip}:{call.local_sip_port};branch=z9hG4bK{call.invite_branch}{self.sip_via_params(route_transport)}",
            f"Max-Forwards: {getattr(call, 'max_forwards', 70)}",
            f"From: {call.from_h}",
            f"To: {call.to_h}",
            f"Call-ID: {call.call_id}",
            f"CSeq: {call.cseq} INVITE",
            f"Contact: {contact}",
            "User-Agent: OpenPagingServer",
            "Allow: INVITE, ACK, CANCEL, OPTIONS, BYE, REGISTER, INFO, PRACK, UPDATE",
            "Supported: 100rel, timer",
            "Session-Expires: 1800",
            "Min-SE: 90",
        ]
        for route_header in call.invite_route_headers:
            lines.append(f"Route: {route_header}")
        lines.extend(call.caller_identity_headers)
        for header in extra_headers or []:
            if ":" in header and "\n" not in header and "\r" not in header:
                lines.append(header)
        if auth_header:
            lines.append(auth_header)
        lines.extend(
            [
                "Content-Type: application/sdp",
                f"Content-Length: {len(sdp.encode('utf-8'))}",
                "",
                sdp,
            ]
        )
        return "\r\n".join(lines)

    def outbound_call_finished(self, call):
        if call is None or bool(getattr(call, "released", False)):
            return True
        for attr in ("finished_event", "disconnected_event"):
            event = getattr(call, attr, None)
            if event is not None:
                try:
                    if event.is_set():
                        return True
                except Exception:
                    pass
        return False

    def send_outbound_rtp_frame(self, call, payload=None):
        if self.outbound_call_finished(call):
            return False
        if not getattr(call, "speaker_media", False):
            self.learn_outbound_media_source(call)
        if not getattr(call, "remote_media_ip", "") or not safe_int(getattr(call, "remote_media_port", 0), 0):
            return False
        frame = bytes(payload or (b"\xff" * 160))
        codec_name = normalize_sip_codec_name(getattr(call, "negotiated_codec", "PCMU")) or "PCMU"
        codec_info = SIP_CODEC_PAYLOADS[codec_name]
        try:
            payload_type = int(getattr(call, "negotiated_payload_type", codec_info["payload_type"]))
        except (TypeError, ValueError):
            payload_type = int(codec_info["payload_type"])
        if not 0 <= payload_type <= 127:
            payload_type = int(codec_info["payload_type"])
        try:
            frame, call.rtp_encoder = self.encode_sip_rtp_payload(codec_name, frame, encoder_state=getattr(call, "rtp_encoder", None))
        except Exception as exc:
            sip_debug(f"outbound rtp encode failed call={getattr(call, 'call_id', '')} codec={codec_name} error={exc}")
            return False
        if not frame:
            return False
        packet = struct.pack(
            "!BBHII",
            0x80,
            payload_type & 0x7F,
            int(call.rtp_sequence) & 0xFFFF,
            int(call.rtp_timestamp) & 0xFFFFFFFF,
            int(call.rtp_ssrc) & 0xFFFFFFFF,
        ) + frame
        try:
            call.rtp_socket.sendto(packet, (call.remote_media_ip, int(call.remote_media_port)))
        except OSError as exc:
            sip_debug(
                f"outbound rtp send failed call={getattr(call, 'call_id', '')} "
                f"local={sip_sockname(getattr(call, 'rtp_socket', None))} "
                f"remote={call.remote_media_ip}:{int(call.remote_media_port)} error={exc}"
            )
            return False
        call.rtp_packets_sent = int(getattr(call, "rtp_packets_sent", 0) or 0) + 1
        if call.rtp_packets_sent <= 3 or call.rtp_packets_sent % 50 == 0:
            sip_debug(
                f"outbound rtp sent call={getattr(call, 'call_id', '')} "
                f"packet={call.rtp_packets_sent} local={sip_sockname(call.rtp_socket)} "
                f"remote={call.remote_media_ip}:{int(call.remote_media_port)} bytes={len(packet)}"
            )
        call.rtp_sequence = (int(call.rtp_sequence) + 1) & 0xFFFF
        call.rtp_timestamp = (int(call.rtp_timestamp) + int(codec_info["samples_per_frame"])) & 0xFFFFFFFF
        return True

    def apply_outbound_invite_response(self, call, response, state=None):
        headers = (response or {}).get("headers") or {}
        body = (response or {}).get("body") or ""
        if body:
            call.remote_sdp_ip = self.sdp_audio_connection_ip(body)
        self.learn_signaling_mapping_from_response(response, state=state, call=call)
        call.to_h = (response or {}).get("to") or call.to_h
        contact = str(headers.get("contact") or "").strip()
        if contact:
            call.remote_contact = contact
        record_routes = (response or {}).get("record_routes") or []
        if record_routes:
            call.record_routes = record_routes
        source_ip = str((response or {}).get("source_ip") or call.remote_sip_ip or "").strip()
        source_port = safe_int((response or {}).get("source_port"), call.remote_sip_port or 5060)
        if source_ip:
            call.remote_sip_ip = source_ip
        if source_port > 0:
            call.remote_sip_port = source_port
        if body:
            remote_media_ip, remote_media_port, _, negotiated_codec, negotiated_payload_type = self.parse_sdp_offer(
                body, call.remote_sip_ip, codec_preferences=getattr(call, "codec_preferences", None),
            )
            if remote_media_port:
                call.remote_media_ip = remote_media_ip
                call.remote_media_port = remote_media_port
                call.negotiated_codec = negotiated_codec
                call.negotiated_payload_type = negotiated_payload_type
                call.set_telephone_event_payload(body)
                self.apply_video_answer(call, body)
                call.rtp_latching_enabled = True
                sip_debug(
                    f"outbound rtp target call={getattr(call, 'call_id', '')} "
                    f"remote={remote_media_ip}:{remote_media_port} local={sip_sockname(getattr(call, 'rtp_socket', None))}"
                )
        self.remember_outbound_state_targets(
            state,
            source_ip,
            [call.remote_contact] + list(call.record_routes or []),
        )
        return bool(getattr(call, "remote_media_ip", "") and safe_int(getattr(call, "remote_media_port", 0), 0))

    def handle_outbound_invite_progress(self, call, response, state=None):
        progress_ready = self.apply_outbound_invite_response(call, response, state=state)
        self.maybe_send_outbound_prack(call, response, state=state)
        on_progress = getattr(call, "on_progress", None)
        if on_progress:
            on_progress(call, response, progress_ready)
        if not progress_ready:
            return False
        if not getattr(call, "transparent", False) and not getattr(call, "media_path_primed", False):
            self.prime_outbound_media_path(call)
            call.media_path_primed = True
        return True

    def allocate_outbound_dialog_cseq(self, call):
        next_value = max(
            safe_int(getattr(call, "next_local_cseq", 0), 0),
            safe_int(getattr(call, "cseq", 0), 0) + 1,
        )
        if next_value <= 0:
            next_value = 1
        call.next_local_cseq = next_value + 1
        return next_value

    def response_requires_prack(self, response):
        status_code = safe_int((response or {}).get("status_code"), 0)
        if status_code < 101 or status_code >= 200:
            return False
        headers = (response or {}).get("headers") or {}
        require_value = str(headers.get("require") or "").lower()
        if "100rel" in require_value:
            return True
        return bool(str(headers.get("rseq") or "").strip())

    def maybe_send_outbound_prack(self, call, response, state=None):
        if not self.response_requires_prack(response):
            return False
        headers = (response or {}).get("headers") or {}
        rseq = str(headers.get("rseq") or "").strip()
        if not rseq or rseq in getattr(call, "pracked_rseqs", set()):
            return False
        route = {"host": call.remote_sip_ip, "port": call.remote_sip_port or 5060, "transport": call.transport or "udp"}
        trunk = self.fetch_trunk_row(call.trunk_id)
        selected_route = None
        selected_state = state
        if trunk:
            selected_route, selected_state = self.choose_outbound_route(trunk)
            route = self.outbound_dialog_route(call, fallback_route=selected_route or route)
        else:
            route = self.outbound_dialog_route(call, fallback_route=route)
        prack = self.build_outbound_prack(call, route, rseq)
        if self.outbound_state_matches_route(selected_state, route):
            self.send_trunk_payload(selected_state, route, prack)
        else:
            self.send_trunk_payload({"id": call.trunk_id, "conn": None, "send_lock": threading.Lock()}, route, prack)
        call.pracked_rseqs.add(rseq)
        return True

    def learn_outbound_media_source(self, call, max_packets=4):
        if not getattr(call, "rtp_latching_enabled", False):
            return False
        sock = getattr(call, "rtp_socket", None)
        if sock is None:
            return False
        learned = False
        for _ in range(max(1, safe_int(max_packets, 4))):
            try:
                ready, _, _ = select.select([sock], [], [], 0)
            except Exception:
                return learned
            if not ready:
                break
            try:
                packet, addr = sock.recvfrom(4096)
            except (BlockingIOError, socket.timeout):
                break
            except OSError:
                break
            if not addr or len(addr) < 2:
                continue
            source_ip = str(addr[0] or "").strip()
            source_port = safe_int(addr[1], 0)
            current_port = safe_int(getattr(call, "remote_media_port", 0), 0)
            if (
                not source_ip
                or source_port <= 0
                or not sip_latchable_rtp_packet(packet)
                or (current_port > 0 and current_port % 2 == 0 and source_port == current_port + 1 and source_port % 2 == 1)
            ):
                continue
            old_ip = str(getattr(call, "remote_media_ip", "") or "")
            old_port = safe_int(getattr(call, "remote_media_port", 0), 0)
            call.remote_media_ip = source_ip
            call.remote_media_port = source_port
            call.rtp_packets_received = int(getattr(call, "rtp_packets_received", 0) or 0) + 1
            if (old_ip, old_port) != (source_ip, source_port) or call.rtp_packets_received <= 3 or call.rtp_packets_received % 50 == 0:
                sip_debug(
                    f"outbound rtp learned call={getattr(call, 'call_id', '')} "
                    f"packet={call.rtp_packets_received} old={old_ip}:{old_port} "
                    f"new={source_ip}:{source_port} local={sip_sockname(sock)} bytes={len(packet)}"
                )
            learned = True
        return learned

    def prime_outbound_media_path(self, call, frame_count=6):
        for _ in range(max(1, int(frame_count or 1))):
            if not self.send_outbound_rtp_frame(call):
                break
            self.learn_outbound_media_source(call)
            time.sleep(0.02)

    def outbound_dialog_request_uri(self, call):
        uri = self.sip_uri_from_header(getattr(call, "remote_contact", ""))
        return uri or getattr(call, "request_uri", "")

    def outbound_dialog_route_headers(self, call):
        return list(reversed(list(getattr(call, "record_routes", []) or [])))

    def sip_uri_has_lr(self, value):
        uri = self.sip_uri_from_header(value)
        return bool(re.search(r"(?:^|;)lr(?:=|;|$)", uri, re.IGNORECASE))

    def outbound_dialog_request_parts(self, call):
        remote_target = self.outbound_dialog_request_uri(call)
        route_set = self.outbound_dialog_route_headers(call)
        if not route_set:
            return remote_target, []
        first_route = route_set[0]
        if self.sip_uri_has_lr(first_route):
            return remote_target, route_set
        strict_request_uri = self.sip_uri_from_header(first_route) or remote_target
        return strict_request_uri, list(route_set[1:]) + [f"<{remote_target}>"]

    def outbound_dialog_route(self, call, fallback_route=None):
        route_set = self.outbound_dialog_route_headers(call)
        target_source = route_set[0] if route_set else getattr(call, "remote_contact", "")
        fallback_route = fallback_route or {}
        fallback_transport = str(
            getattr(call, "transport", "")
            or fallback_route.get("transport")
            or "udp"
        ).lower()
        fallback_ip = str(
            getattr(call, "remote_sip_ip", "")
            or fallback_route.get("host")
            or ""
        ).strip()
        fallback_port = safe_int(
            getattr(call, "remote_sip_port", 0)
            or fallback_route.get("port")
            or 5060,
            5060,
        )
        host, port, transport = self.parse_sip_target(
            target_source,
            fallback_ip=fallback_ip,
            fallback_port=fallback_port,
            fallback_transport=fallback_transport,
        )
        return {
            "host": host or fallback_ip,
            "port": safe_int(port, fallback_port),
            "transport": (transport or fallback_transport).lower(),
        }

    def outbound_invite_route(self, call, fallback_route=None):
        route = dict(getattr(call, "invite_route", {}) or {})
        if route:
            return route
        fallback_route = fallback_route or {}
        return {
            "host": str(
                fallback_route.get("host")
                or getattr(call, "remote_sip_ip", "")
                or ""
            ).strip(),
            "port": safe_int(
                fallback_route.get("port")
                or getattr(call, "remote_sip_port", 0)
                or 5060,
                5060,
            ),
            "transport": str(
                fallback_route.get("transport")
                or getattr(call, "transport", "")
                or "udp"
            ).strip().lower(),
        }

    def outbound_state_aliases(self, state):
        aliases = set()
        for value in state.get("route_aliases") or set():
            text = str(value or "").strip().lower()
            if text:
                aliases.add(text)
        for value in state.get("trusted_ips") or set():
            text = str(value or "").strip().lower()
            if text:
                aliases.add(text)
        return aliases

    def remember_outbound_state_targets(self, state, source_ip="", header_values=None):
        if state is None:
            return
        trusted_ips = set(state.get("trusted_ips") or set())
        route_aliases = set(state.get("route_aliases") or set())
        source_ip = str(source_ip or "").strip()
        if source_ip:
            trusted_ips.add(source_ip)
            route_aliases.add(source_ip)
        for value in header_values or []:
            host, _port, _transport = self.parse_sip_target(value)
            host = str(host or "").strip()
            if not host:
                continue
            route_aliases.add(host)
            resolved = self.resolve_host_ips(host)
            if resolved:
                trusted_ips |= set(resolved)
            elif re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", host):
                trusted_ips.add(host)
        state["trusted_ips"] = trusted_ips
        state["route_aliases"] = route_aliases | trusted_ips

    def outbound_state_matches_route(self, state, route):
        if state is None:
            return False
        active_route = state.get("active_route") or {}
        wanted_transport = str(route.get("transport") or "udp").strip().lower()
        active_transport = str(active_route.get("transport") or "udp").strip().lower()
        if wanted_transport in {"tcp", "tls"} and active_transport == wanted_transport and state.get("conn") is not None:
            return True
        candidate_host = str(route.get("host") or "").strip().lower()
        aliases = self.outbound_state_aliases(state)
        return (
            (
                str(active_route.get("host") or "").strip().lower() == candidate_host
                or (candidate_host and candidate_host in aliases)
            )
            and safe_int(active_route.get("port"), 0) == safe_int(route.get("port"), 0)
            and active_transport == wanted_transport
        )

    def send_outbound_ack(self, call, response=None):
        invite_cseq = safe_int(getattr(call, "cseq", 0), 0)
        if invite_cseq in getattr(call, "acked_invite_cseqs", set()):
            return
        status_code = safe_int((response or {}).get("status_code"), 0)
        use_dialog_route = 200 <= status_code < 300
        if use_dialog_route:
            route = self.outbound_dialog_route(call, fallback_route=call.invite_route)
        else:
            route = self.outbound_invite_route(call)
        ack = self.build_outbound_ack(call, route, dialog=use_dialog_route)
        self.send_outbound_dialog_payload(call, route, ack)
        call.acked_invite_cseqs.add(invite_cseq)

    def build_outbound_ack(self, call, route, dialog=True):
        transport = str(route.get("transport") or "udp").lower()
        local_ip = call.local_sip_ip
        if dialog:
            request_uri, route_headers = self.outbound_dialog_request_parts(call)
            branch = f"z9hG4bK{uuid.uuid4().hex[:10]}"
        else:
            request_uri = getattr(call, "request_uri", "") or self.target_uri_for_number(call.number, route)
            route_headers = list(getattr(call, "invite_route_headers", []) or [])
            branch = f"z9hG4bK{getattr(call, 'invite_branch', uuid.uuid4().hex[:10])}"
        lines = [
            f"ACK {request_uri} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {local_ip}:{call.local_sip_port};branch={branch}{self.sip_via_params(transport)}",
            f"From: {call.from_h}",
            f"To: {call.to_h}",
            f"Call-ID: {call.call_id}",
            f"CSeq: {call.cseq} ACK",
            "Max-Forwards: 70",
            "Content-Length: 0",
        ]
        for rr in route_headers:
            lines.append(f"Route: {rr}")
        return "\r\n".join(lines) + "\r\n\r\n"

    def build_outbound_cancel(self, call, route):
        transport = str(route.get("transport") or "udp").lower()
        local_ip = call.local_sip_ip
        lines = [
            f"CANCEL {call.request_uri} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {local_ip}:{call.local_sip_port};branch=z9hG4bK{call.invite_branch}{self.sip_via_params(transport)}",
            f"From: {call.from_h}",
            f"To: {call.invite_to_h}",
            f"Call-ID: {call.call_id}",
            f"CSeq: {call.cseq} CANCEL",
            "Max-Forwards: 70",
            "Content-Length: 0",
        ]
        for route_header in list(getattr(call, "invite_route_headers", []) or []):
            lines.insert(-1, f"Route: {route_header}")
        return "\r\n".join(lines) + "\r\n\r\n"

    def build_outbound_prack(self, call, route, rseq):
        transport = str(route.get("transport") or call.transport or "udp").lower()
        local_ip = call.local_sip_ip
        request_uri, route_headers = self.outbound_dialog_request_parts(call)
        cseq = self.allocate_outbound_dialog_cseq(call)
        lines = [
            f"PRACK {request_uri} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {local_ip}:{call.local_sip_port};branch=z9hG4bK{uuid.uuid4().hex[:10]}{self.sip_via_params(transport)}",
            f"From: {call.from_h}",
            f"To: {call.to_h}",
            f"Call-ID: {call.call_id}",
            f"CSeq: {cseq} PRACK",
            "Max-Forwards: 70",
            f"RAck: {rseq} {call.cseq} INVITE",
            f"Contact: <sip:openpagingserver@{local_ip}:{call.local_sip_port};{self.sip_contact_transport_param(transport)}>",
            "User-Agent: OpenPagingServer",
            "Content-Length: 0",
        ]
        for rr in route_headers:
            lines.append(f"Route: {rr}")
        return "\r\n".join(lines) + "\r\n\r\n"

    def build_outbound_bye(self, call, route):
        transport = str(route.get("transport") or call.transport or "udp").lower()
        local_ip = call.local_sip_ip
        cseq = getattr(call, "bye_cseq", None)
        if cseq is None:
            cseq = self.allocate_outbound_dialog_cseq(call)
            call.bye_cseq = cseq
        request_uri, route_headers = self.outbound_dialog_request_parts(call)
        lines = [
            f"BYE {request_uri} SIP/2.0",
            f"Via: SIP/2.0/{transport.upper()} {local_ip}:{call.local_sip_port};branch=z9hG4bK{uuid.uuid4().hex[:10]}{self.sip_via_params(transport)}",
            f"From: {call.from_h}",
            f"To: {call.to_h}",
            f"Call-ID: {call.call_id}",
            f"CSeq: {cseq} BYE",
            "Max-Forwards: 70",
            f"Contact: <sip:openpagingserver@{local_ip}:{call.local_sip_port};{self.sip_contact_transport_param(transport)}>",
        ]
        for rr in route_headers:
            lines.append(f"Route: {rr}")
        reason_text = str(getattr(call, "hangup_reason", "") or "").replace("\\", "\\\\").replace('"', "'").replace("\r", " ").replace("\n", " ").strip()
        if reason_text:
            lines.append(f'Reason: SIP;cause=200;text="{reason_text[:120]}"')
        lines.append("Content-Length: 0")
        return "\r\n".join(lines) + "\r\n\r\n"

    def response_reason_text(self, status_code):
        status_code = safe_int(status_code, 0)
        mapping = {
            401: "Authentication failed",
            403: "Authentication failed",
            404: "Number not found",
            408: "Request timed out",
            480: "Temporarily unavailable",
            486: "Busy",
            487: "Cancelled",
            488: "Not acceptable here",
            500: "Server error",
            503: "Service unavailable",
        }
        return mapping.get(status_code, f"Call failed ({status_code})" if status_code else "Call failed")

    def wait_for_outbound_invite_final_response(self, txn, call, state, timeout):
        deadline = time.monotonic() + max(0.1, float(timeout))
        responses = []
        cancelling = False
        cancel_event = getattr(call, "cancel_event", None)
        while time.monotonic() < deadline and not self.stop_event.is_set():
            if cancel_event and cancel_event.is_set():
                if call.transparent:
                    break
                if call.invite_provisional and not call.invite_cancel_sent:
                    self.cancel_outbound_invite(call)
                    deadline = time.monotonic() + 5
                elif not cancelling:
                    deadline = min(deadline, time.monotonic() + 5)
                cancelling = True
            remaining = max(0.05, deadline - time.monotonic())
            try:
                response = txn.get(timeout=min(remaining, 0.1) if cancel_event else remaining)
            except queue.Empty:
                continue
            responses.append(response)
            status_code = safe_int(response.get("status_code"), 0)
            if 100 <= status_code < 200:
                call.invite_provisional = True
                try:
                    self.handle_outbound_invite_progress(call, response, state=state)
                except Exception:
                    traceback.print_exc()
                continue
            return response, responses
        return None, responses

    def inbound_auth_host_from_status(self, status):
        raw = str(status or "").strip()
        if not raw or "," not in raw:
            return ""
        candidate = raw.split(",", 1)[0].strip()
        low = candidate.lower()
        if not candidate or low.startswith("online") or low.startswith("offline") or low.startswith("error"):
            return ""
        return candidate

    def choose_outbound_route(self, trunk):
        auth_type = str(trunk.get("auth") or "").upper()
        trunk_type = str(trunk.get("trunk_type") or "").upper()
        servers = trunk.get("servers") or []
        if not servers:
            servers = [clean for clean in (self.clean_trunk_server(item) for item in self.parse_servers_json(trunk.get("servers_json"))[:8]) if clean]
            if servers:
                trunk["servers"] = servers
        if not self.is_outbound_trunk_row(trunk) and (auth_type == "IP" or trunk_type == "IP" or trunk_type == "INBOUND_AUTH" or auth_type == "USERPASS"):
            with self.lock:
                username = str(trunk.get("username") or "")
                registration = self.registration_peers.get(username) if auth_type == "USERPASS" and self.registrations.get(username, 0) > time.time() else None
            if registration:
                route, state = registration
                state.setdefault("id", str(trunk.get("id")))
                return dict(route), state
            if trunk.get("id") == freepbx.TRUNK:
                return None, None
            if trunk.get("speaker_delay") is not None:
                return None, None
            host = str(trunk.get("connected_server") or "").strip()
            transport = str(trunk.get("connected_transport") or "udp").strip().lower() or "udp"
            if not host:
                host = self.inbound_auth_host_from_status(trunk.get("status"))
            if host:
                return {"host": host, "port": 5061 if transport == "tls" else 5060, "transport": transport}, None
            host = str(trunk.get("ipaddr") or "").strip()
            if not host or host == "0.0.0.0":
                return None, None
            if "/" in host:
                try:
                    network = ipaddress.ip_network(host, strict=False)
                except ValueError:
                    return None, None
                if network.num_addresses != 1:
                    return None, None
                host = str(network.network_address)
            return {"host": host, "port": 5060, "transport": "udp"}, None
        with self.outbound_lock:
            state = self.outbound_trunks.get(str(trunk.get("id")))
        if state and state.get("active_route"):
            return dict(state["active_route"]), state
        for server_row in servers:
            routes = self.resolve_trunk_server_routes(server_row)
            if routes:
                return dict(routes[0]), state
        return None, state

    def inbound_video(self, body, source, trunk_id, nat_mode):
        if "m=video " not in body or (self.fetch_trunk_row(trunk_id) or {}).get("device_kind") in video.ATA_KINDS:
            return None
        return video.read_media(self, body, source, video.preferences(self), nat_mode)

    def inbound_video_leg(self, media, signal_ip, transport, nat_mode):
        return video.Leg(self, lambda sock: self.inbound_media_address_for_source(
            sock, media.ip, self.local_ip_for(media.ip), signal_ip, transport=transport, nat_mode=nat_mode,
        ))

    def echo_video_answer(self, session, body, source_ip, origin, nat_mode, signal_ip, transport):
        incoming = self.inbound_video(body, source_ip, origin, nat_mode)
        can_echo = incoming and incoming.sends and incoming.receives
        if can_echo and not session.video_leg:
            try:
                session.video_leg = self.inbound_video_leg(incoming, signal_ip, transport, nat_mode)
            except SipCongestionError:
                return None
        leg = session.video_leg
        if not leg:
            return None
        answer = incoming.answer(leg.ip, leg.port, incoming.formats[:1], True, True) if can_echo else None
        leg.set_remote(video.restrict(incoming, answer))
        return answer

    def outbound_video_offer(self, call, anchored=False):
        leg = getattr(call, "video_leg", None)
        if not leg:
            return None
        incoming = call.incoming_video
        if getattr(call, "direct_offer", None) and not anchored:
            media = incoming
        else:
            media = video.Media(leg.ip, leg.port, incoming.formats, incoming.sends, incoming.receives, profile=incoming.profile)
        call.video_offer = media
        return media

    def apply_video_answer(self, call, body):
        offer = getattr(call, "video_offer", None)
        if not offer:
            return
        media = video.read_media(self, body, call.remote_sip_ip, [item.codec for item in offer.formats], call.video_nat_mode)
        remote = video.accept_answer(offer, media)
        if remote and call.video_require_both and not remote.sends:
            remote = None
        call.video_leg.set_remote(remote)

    def call_video_answer(self, incoming, leg, peers, require_both, direct_peer=None):
        if not incoming or not leg:
            return None
        address = (direct_peer.ip, direct_peer.port) if direct_peer else (leg.ip, leg.port)
        if direct_peer:
            incoming = video.Media(
                incoming.ip, incoming.port,
                tuple(item for item in incoming.formats if any(
                    item.payload == other.payload and item.compatible(other) for other in direct_peer.formats
                )),
                incoming.sends, incoming.receives, incoming.rtcp, incoming.profile,
            )
        answer = video.answer_bridge(incoming, peers, *address, require_both)
        leg.set_remote(video.restrict(incoming, answer))
        if answer and direct_peer and direct_peer.rtcp:
            return video.Media(answer.ip, answer.port, answer.formats, answer.sends, answer.receives, direct_peer.rtcp, answer.profile)
        return answer

    def direct_caller(self, origin, body, source_ip, media_ip):
        trunk = self.fetch_trunk_row(origin) or {}
        if not trunk.get("direct_media"):
            reason = "caller disabled"
        elif media_ip != self.sdp_audio_connection_ip(body) or self.sdp_offer_is_hold(body):
            reason = "unusable SDP or hold"
        elif source_ip == media_ip:
            return True
        elif trunk.get("speaker_delay") is not None:
            reason = "speaker media differs from registration"
        elif transparent.local_media_path(source_ip, source_ip, False):
            return True
        else:
            reason = "nonlocal signaling source"
        sip_debug(f"direct RTP skipped trunk={origin} signaling={source_ip} media={media_ip} reason={reason}")
        return False

    def direct_answer_matches(self, call):
        return (
            getattr(call, "remote_sdp_ip", "") == call.remote_sip_ip == call.remote_media_ip == call.direct_host
            and call.remote_media_port and call.direct_offer[2].get(call.negotiated_codec) == call.negotiated_payload_type
            and (
                not getattr(call, "video_leg", None) or not call.video_leg.remote
                or call.video_leg.remote.ip == call.remote_media_ip
            )
        )

    def place_outbound_call(self, trunk_id, number, caller_id_number="", caller_id_name="", alert_info_value="", custom_headers=None, answer_timeout=45, trunk_fallback=None, direct_offer=None, cancel_event=None, max_forwards=70, codec_preferences=None, on_progress=None, caller_identity=None, transparent_call=False, incoming_video=None, video_require_both=False):
        trunk = self.fetch_trunk_row(trunk_id)
        if not trunk and isinstance(trunk_fallback, dict):
            trunk = dict(trunk_fallback)
            trunk["id"] = str(trunk.get("id") or trunk_id).strip()
            if self.is_outbound_trunk_row(trunk):
                trunk["servers"] = [clean for clean in (self.clean_trunk_server(item) for item in self.parse_servers_json(trunk.get("servers_json"))[:8]) if clean]
            sip_debug(
                f"place_outbound_call using_fallback trunk_id={trunk.get('id')} "
                f"auth={trunk.get('auth')} trunk_type={trunk.get('trunk_type')}"
            )
        if not trunk:
            raise SipOutboundRouteError("SIP trunk not found")
        route, state = self.choose_outbound_route(trunk)
        if not route:
            raise SipOutboundRouteError("No reachable SIP server is configured for this trunk")
        local_media_ip = self.local_ip_for(route.get("host"))
        nat_mode = clean_nat_mode(trunk.get("outbound_nat"), "auto")
        if state is not None and route.get("transport") in {"tcp", "tls"} and state.get("conn") is None:
            self.open_outbound_state_connection(state, route)
        local_sip_ip, local_sip_port = self.local_signaling_address(route, state=state, nat_mode=nat_mode)
        local_media_socket = self.bind_rtp_socket()
        try:
            advertised_media_ip, advertised_media_port = self.outbound_media_address_for_route(
                local_media_socket, route, local_media_ip, local_sip_ip, nat_mode=nat_mode,
            )
            call = OutboundSipCall(
                self, uuid.uuid4().hex, trunk.get("id"), number, str(route.get("transport") or "udp").lower(),
                local_media_socket, local_media_ip, advertised_media_ip, advertised_media_port, local_sip_ip, local_sip_port,
            )
        except Exception:
            local_media_socket.close()
            raise
        peer_agent = state.get("server_agent") if state is not None else ""
        call.peer_agent = self.cisco_cucm_agent(peer_agent) or self.cisco_cucm_agent(trunk.get("status"))
        call.cucm_narrowband = self.platform_specific_optimizations_enabled() and (bool(state.get("cucm_narrowband")) if state is not None else bool(call.peer_agent))
        call.invite_route = dict(route)
        call.invite_state = state if state is not None else {
            "id": call.trunk_id, "conn": None, "send_lock": threading.Lock(), "active_route": call.invite_route,
        }
        call.cancel_event = cancel_event
        call.max_forwards = max_forwards
        call.codec_preferences = codec_preferences
        call.on_progress = on_progress
        call.caller_identity = caller_identity
        call.hold_capable = trunk.get("speaker_delay") is not None and trunk.get("device_kind") in moh.KINDS
        call.transparent = transparent_call
        call.cdr_id = None
        if not transparent_call:
            identity_number = caller_identity.get("number") if isinstance(caller_identity, dict) else ""
            call.cdr_id = transparent.start_call_detail_record(
                self.connect_db, call.call_id, "outbound",
                identity_number or caller_id_number or trunk.get("caller_id_number"), number,
            )
        call.video_leg = None
        call.incoming_video = incoming_video
        call.video_require_both = video_require_both
        call.video_nat_mode = nat_mode
        if (incoming_video and trunk.get("device_kind") not in video.ATA_KINDS
                and (incoming_video.sends or not video_require_both and incoming_video.receives)):
            try:
                call.video_leg = video.Leg(self, lambda sock: self.outbound_media_address_for_route(
                    sock, route, local_media_ip, local_sip_ip, nat_mode=nat_mode,
                ))
            except SipCongestionError:
                pass
        if direct_offer:
            host = route.get("host")
            if not trunk.get("direct_media"):
                decision = "callee disabled"
            elif call.video_leg and incoming_video.ip != direct_offer[0]:
                decision = "separate video address"
            elif self.sip_nat_should_advertise(host, local_media_ip, nat_mode=nat_mode):
                decision = "external NAT address"
            elif not transparent.local_media_path(
                direct_offer[0], host, self.read_setting("sip_direct_media_cross_subnets") == "1",
            ):
                decision = "no eligible local subnet"
            else:
                call.direct_offer = direct_offer
                call.direct_host = host
                decision = "offered"
            sip_debug(f"direct RTP call={call.call_id} media={direct_offer[0]} peer={host} decision={decision}")
        offered_ip, offered_port = call.direct_offer[:2] if getattr(call, "direct_offer", None) else (advertised_media_ip, advertised_media_port)
        sip_debug(
            f"outbound rtp offer call={call.call_id} local={sip_sockname(local_media_socket)} "
            f"advertised={offered_ip}:{offered_port} route={route.get('host')}:{route.get('port')}"
        )
        if caller_id_number:
            trunk["caller_id_number"] = caller_id_number
        if caller_id_name:
            trunk["caller_id_name"] = caller_id_name
        extra_headers = []
        alert_value = str(alert_info_value or "").strip()
        if alert_value:
            extra_headers.append(f"Alert-Info: {alert_value}")
        for item in custom_headers or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "").strip()
            if not name or ":" in name or "\r" in name or "\n" in name or "\r" in value or "\n" in value:
                continue
            extra_headers.append(f"{name}: {value}")
        timeout_value = max(0, safe_int(answer_timeout, 45))
        with self.outbound_lock:
            self.outbound_calls[call.call_id] = call
        try:
            challenge_header = None
            for attempt in range(2):
                if cancel_event and cancel_event.is_set():
                    return self.fail_outbound_call(call, "Cancelled")
                auth_header = None
                if challenge_header:
                    proxy = challenge_header[0] == 407
                    auth_header = self.build_digest_header(
                        challenge_header[1],
                        str(trunk.get("username") or "").strip(),
                        str(trunk.get("password") or "").strip(),
                        "INVITE",
                        self.target_uri_for_number(number, route),
                        proxy=proxy,
                    )
                request = self.build_outbound_invite(call, trunk, route, auth_header=auth_header, extra_headers=extra_headers)
                cseq = f"{call.cseq} INVITE"
                txn = self.start_client_transaction(call.call_id, cseq)
                try:
                    self.send_trunk_payload(call.invite_state, route, request)
                    response, _responses = self.wait_for_outbound_invite_final_response(
                        txn,
                        call,
                        state,
                        timeout_value if timeout_value > 0 else 3600,
                    )
                finally:
                    self.finish_client_transaction(call.call_id, cseq)
                if response is None:
                    if (timeout_value != 0 or (cancel_event and cancel_event.is_set())) and call.invite_provisional:
                        self.cancel_outbound_invite(call)
                    if cancel_event and cancel_event.is_set():
                        return self.fail_outbound_call(call, "Cancelled")
                    sip_debug(
                        f"outbound invite timeout call={call.call_id} trunk={trunk.get('id')} "
                        f"number={number} route={route.get('host')}:{route.get('port')} provisional={call.invite_provisional}"
                    )
                    return self.fail_outbound_call(call, "Answer timed out")
                status_code = safe_int(response.get("status_code"), 0)
                call.invite_status = status_code
                self.apply_outbound_invite_response(call, response, state=state)
                sip_debug(
                    f"outbound invite response call={call.call_id} trunk={trunk.get('id')} "
                    f"number={number} status={status_code} route={route.get('host')}:{route.get('port')}"
                )
                if status_code >= 200:
                    self.send_outbound_ack(call, response=response)
                if cancel_event and cancel_event.is_set():
                    if 200 <= status_code < 300:
                        call.mark_answered()
                        self.finish_outbound_call(call.call_id)
                        call.answered = False
                        call.mark_failed("Cancelled")
                        transparent.update_call_detail_record(
                            self.connect_db, getattr(call, "cdr_id", None),
                            status="failed", ended=True, detail="Cancelled",
                        )
                        return call
                    return self.fail_outbound_call(call, "Cancelled")
                if status_code in {401, 407} and attempt == 0:
                    header_name = "Proxy-Authenticate" if status_code == 407 else "WWW-Authenticate"
                    challenge_value = response.get("headers", {}).get(header_name.lower()) or ""
                    if not challenge_value:
                        return self.fail_outbound_call(call, "Authentication failed")
                    challenge_header = (status_code, challenge_value)
                    call.cseq += 1
                    continue
                if status_code != 200:
                    return self.fail_outbound_call(call, self.response_reason_text(status_code))
                if not call.remote_media_port:
                    call.mark_answered()
                    self.finish_outbound_call(call.call_id)
                    call.answered = False
                    call.mark_failed("Remote endpoint did not offer audio")
                    transparent.update_call_detail_record(
                        self.connect_db, getattr(call, "cdr_id", None),
                        status="failed", ended=True, detail="Remote endpoint did not offer audio",
                    )
                    return call
                if not getattr(call, "direct_offer", None) and not call.media_path_primed and not (on_progress and trunk.get("speaker_delay") is not None):
                    self.prime_outbound_media_path(call)
                    call.media_path_primed = True
                call.mark_answered()
                transparent.update_call_detail_record(
                    self.connect_db, call.cdr_id, status="answered", answered=True,
                )
                sip_debug(
                    f"outbound invite answered call={call.call_id} trunk={trunk.get('id')} "
                    f"number={number} codec={getattr(call, 'negotiated_codec', 'PCMU')} "
                    f"remote_media={call.remote_media_ip}:{call.remote_media_port}"
                )
                return call
            return self.fail_outbound_call(call, "Authentication failed")
        except Exception as exc:
            print_developer_log(f"Outbound SIP call failed on trunk {trunk_id}: {exc}")
            return self.fail_outbound_call(call, "Call failed")

    def send_outbound_dialog_payload(self, call, route, payload):
        state = call.invite_state
        if not self.outbound_state_matches_route(state, route):
            state = {"id": call.trunk_id, "conn": None, "send_lock": threading.Lock()}
        self.send_trunk_payload(state, route, payload)

    def cancel_outbound_invite(self, call):
        if not call.invite_cancel_sent:
            route = self.outbound_invite_route(call)
            self.send_trunk_payload(call.invite_state, route, self.build_outbound_cancel(call, route))
            call.invite_cancel_sent = True

    def finish_outbound_call(self, call_id):
        with self.outbound_lock:
            call = self.outbound_calls.pop(str(call_id), None)
        if call is None:
            return
        call.released = True
        call.mark_disconnected()
        transparent.update_call_detail_record(
            self.connect_db, getattr(call, "cdr_id", None),
            status="completed" if call.answered else "missed", ended=True,
        )
        try:
            if call.answered:
                route = self.outbound_dialog_route(call, fallback_route=call.invite_route)
                self.send_outbound_dialog_payload(call, route, self.build_outbound_bye(call, route))
            elif call.invite_provisional:
                self.cancel_outbound_invite(call)
        except Exception as exc:
            sip_debug(f"outbound hangup failed call={call.call_id}: {exc}")
        finally:
            try:
                if getattr(call, "video_leg", None):
                    call.video_leg.close()
                call.rtp_socket.close()
            except OSError:
                pass

    def fail_outbound_call(self, call, reason):
        with self.outbound_lock:
            self.outbound_calls.pop(str(call.call_id), None)
        call.released = True
        call.mark_failed(reason)
        transparent.update_call_detail_record(
            self.connect_db, getattr(call, "cdr_id", None), status="failed", ended=True, detail=reason,
        )
        try:
            if getattr(call, "video_leg", None):
                call.video_leg.close()
            call.rtp_socket.close()
        except Exception:
            pass
        return call

    def reanchor_transparent_call(self, call, cancel):
        """Move an answered outbound dialog onto the server's existing RTP socket."""
        trunk = self.fetch_trunk_row(call.trunk_id)
        if not trunk:
            return False
        selected_route, state = self.choose_outbound_route(trunk)
        route = self.outbound_dialog_route(call, fallback_route=selected_route or call.invite_route)
        sending_state = state if self.outbound_state_matches_route(state, route) else {
            "id": call.trunk_id, "conn": None, "send_lock": threading.Lock(),
        }
        request_uri, route_headers = self.outbound_dialog_request_parts(call)
        transport = str(route.get("transport") or call.transport).lower()
        sequence = self.allocate_outbound_dialog_cseq(call)
        via = (
            f"Via: SIP/2.0/{transport.upper()} {call.local_sip_ip}:{call.local_sip_port};"
            f"branch=z9hG4bK{uuid.uuid4().hex}{self.sip_via_params(transport)}"
        )
        headers = [
            via, f"From: {call.from_h}", f"To: {call.to_h}", f"Call-ID: {call.call_id}",
            "Max-Forwards: 70", *[f"Route: {value}" for value in route_headers],
            *getattr(call, "caller_identity_headers", []),
        ]
        session = getattr(call, "transparent_session", None)
        if session is not None:
            session.sdp_versions[1] += 1
        sdp = self.build_invite_sdp(
            call.advertised_media_ip, call.advertised_media_port, codec_names=call.codec_preferences,
            sdp_version=session.sdp_versions[1] if session is not None else 2,
            video_media=self.outbound_video_offer(call, anchored=True),
        )
        cseq = f"{sequence} INVITE"
        request = "\r\n".join([
            f"INVITE {request_uri} SIP/2.0", *headers, f"CSeq: {cseq}",
            f"Contact: <sip:openpagingserver@{call.local_sip_ip}:{call.local_sip_port};{self.sip_contact_transport_param(transport)}>",
            "Content-Type: application/sdp", f"Content-Length: {len(sdp.encode('utf-8'))}", "", sdp,
        ])
        txn = self.start_client_transaction(call.call_id, cseq)
        try:
            self.send_trunk_payload(sending_state, route, request)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not cancel.is_set() and not self.outbound_call_finished(call):
                try:
                    response = txn.get(timeout=.1)
                except queue.Empty:
                    continue
                status = safe_int(response.get("status_code"), 0)
                if status < 200:
                    continue
                if status >= 300:
                    ack = "\r\n".join([f"ACK {request_uri} SIP/2.0", *headers, f"CSeq: {sequence} ACK", "Content-Length: 0", "", ""])
                    self.send_trunk_payload(sending_state, route, ack)
                    return False
                call.cseq = sequence
                call.direct_offer = None
                media_ip, media_port, _, codec, payload_type = self.parse_sdp_offer(
                    response.get("body") or "", call.remote_sip_ip, codec_preferences=call.codec_preferences,
                )
                call.remote_media_ip = media_ip
                call.remote_media_port = media_port
                call.negotiated_codec = codec
                call.negotiated_payload_type = payload_type
                self.apply_video_answer(call, response.get("body") or "")
                self.send_outbound_ack(call, response=response)
                return bool(media_port)
        finally:
            self.finish_client_transaction(call.call_id, cseq)
        return False

    def reanchor_transparent_inbound(self, call):
        """Move the caller leg to the server's RTP socket inside the existing dialog."""
        session = call["session"]
        target_ip, target_port, transport = self.bye_network_target(call)
        peer = dict(call, remote_sip_ip=target_ip, remote_sip_port=target_port, transport=transport)
        target = self.sip_uri_from_header(call["contact"])
        if not target:
            return None
        sequence = call["local_cseq"]
        call["local_cseq"] += 1
        local_ip, local_port = call["local_sip_ip"], call["local_sip_port"]
        via_prefix = f"Via: SIP/2.0/{transport.upper()} {local_ip}:{local_port};branch=z9hG4bK"
        branch = uuid.uuid4().hex
        headers = [
            f"From: {call['to_h']}", f"To: {call['from_h']}", f"Call-ID: {call['call_id']}",
            "Max-Forwards: 70", *[f"Route: {route}" for route in call["record_routes"]],
        ]
        session.sdp_versions[0] += 1
        codec = call["codec"]
        leg = getattr(session, "video_leg", None)
        video_offer = video.local_offer(leg)
        sdp = self.build_invite_sdp(
            *call["anchor"], codec_names=[codec], payload_type_overrides={codec: call["codec_payload_type"]},
            sdp_version=session.sdp_versions[0], video_media=video_offer,
        )
        cseq = f"{sequence} INVITE"
        packet = "\r\n".join([
            f"INVITE {target} SIP/2.0", via_prefix + branch, *headers, f"CSeq: {cseq}",
            f"Contact: <sip:OpenPagingServer@{local_ip}:{local_port};{self.sip_contact_transport_param(transport)}>",
            "Content-Type: application/sdp", f"Content-Length: {len(sdp.encode('utf-8'))}", "", sdp,
        ])
        txn = self.start_client_transaction(call["call_id"], cseq)
        try:
            self.send_packet_to_call(peer, packet)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not session.stopped.is_set():
                try:
                    response = txn.get(timeout=.1)
                except queue.Empty:
                    continue
                status = safe_int(response.get("status_code"), 0)
                if status < 200:
                    continue
                ack_branch = uuid.uuid4().hex if status < 300 else branch
                ack_target = target
                if status < 300:
                    ack_target = self.sip_uri_from_header(response.get("headers", {}).get("contact")) or target
                ack = "\r\n".join([
                    f"ACK {ack_target} SIP/2.0", via_prefix + ack_branch, *headers, f"CSeq: {sequence} ACK",
                    "Content-Length: 0", "", "",
                ])
                self.send_packet_to_call(peer, ack)
                if status >= 300:
                    return None
                answer = response.get("body") or ""
                ip, port, _, answer_codec, pt = self.parse_sdp_offer(answer, call["remote_sip_ip"], codec_preferences=[codec])
                if port and answer_codec == codec:
                    if video_offer:
                        remote = video.read_media(self, answer, call["remote_sip_ip"],
                                                  [item.codec for item in video_offer.formats], call.get("nat_mode"))
                        leg.set_remote(video.accept_answer(video_offer, remote))
                    return ip, port, answer_codec, pt
                return None
        finally:
            self.finish_client_transaction(call["call_id"], cseq)
        return None

    def transparent_sdp_direction(self, body):
        session_direction = "sendrecv"
        media = ""
        for raw in body.splitlines():
            line = raw.strip().lower()
            if line.startswith("m="):
                media = line[2:].split(" ", 1)[0]
            elif line in {"a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive"}:
                if media == "audio":
                    return line[2:]
                if not media:
                    session_direction = line[2:]
        return session_direction

    def transparent_reinvite(self, session, side, headers, body, addr, transport, conn, send):
        with self.lock:
            inbound = self.calls.get(session.call_id)
        if not inbound:
            send(self.build_response(headers, "481 Call/Transaction Does Not Exist"))
            return
        outbound = session.outbound
        local_tag = inbound["local_tag"] if side == 0 else outbound.local_tag
        remote_header = inbound["from_h"] if side == 0 else outbound.to_h
        remote_ip = inbound["remote_sip_ip"] if side == 0 else outbound.remote_sip_ip
        signal_ip = inbound["local_sip_ip"] if side == 0 else outbound.local_sip_ip
        signal_port = inbound["local_sip_port"] if side == 0 else outbound.local_sip_port

        def tag(value):
            match = re.search(r"(?:^|;)\s*tag=([^;\s>]+)", value, re.I)
            return match.group(1) if match else ""

        def answer(status, sdp=""):
            return self.build_response(
                headers, status, body=sdp, local_ip=signal_ip, local_port=signal_port,
                transport=transport, call_tag=local_tag,
            )

        if (
            addr[0] != remote_ip or tag(self.get_first(headers, "To")) != local_tag
            or not tag(remote_header) or tag(self.get_first(headers, "From")) != tag(remote_header)
        ):
            send(answer("481 Call/Transaction Does Not Exist"))
            return
        match = re.fullmatch(r"(\d+)\s+INVITE", self.get_first(headers, "CSeq").strip(), re.I)
        if not match:
            send(answer("400 Bad Request"))
            return
        sequence = int(match.group(1))
        if not session.reinvite_lock.acquire(blocking=False):
            send(answer("100 Trying" if session.active_reinvite == (side, sequence) else "491 Request Pending"))
            return
        session.active_reinvite = (side, sequence)
        try:
            cached = session.reinvite_responses.get(side)
            if cached and cached[0] == sequence:
                send(cached[1])
                return
            if sequence <= session.remote_sequences[side]:
                send(answer("500 CSeq Out of Order"))
                return
            session.pending_sdp_answers = {
                leg: pending for leg, pending in session.pending_sdp_answers.items() if pending[1] > time.monotonic()
            }
            if session.pending_sdp_answers:
                send(answer("491 Request Pending"))
                return
            session.remote_sequences[side] = sequence
            selected = session.media_parameters[side]
            previous_ip, previous_port, codec, payload_type = selected
            peer = (previous_ip, previous_port)
            direction = "sendrecv"
            has_video = False
            if body:
                payloads = {}
                preferences = list(dict.fromkeys([codec, session.media_parameters[1 - side][2], *self.sip_codec_preferences()]))
                ip, port, has_video, codec, payload_type = self.parse_sdp_offer(
                    body, remote_ip, nat_mode=inbound["nat_mode"] if side == 0 else None,
                    codec_preferences=preferences, codec_payloads=payloads,
                )
                if port is None or not payloads:
                    send(answer("488 Not Acceptable Here"))
                    return
                direction = self.transparent_sdp_direction(body)
                if not port or self.sdp_audio_connection_ip(body) == "0.0.0.0":
                    direction = "inactive"
                else:
                    peer = (ip, port)
            else:
                port = previous_port

            leg, other = (session.video_leg, outbound.video_leg) if side == 0 else (outbound.video_leg, session.video_leg)
            previous_video = leg.remote if leg else None
            offered_video = None
            if body and leg and other and other.remote:
                formats = (previous_video or other.remote).formats
                offered_video = video.read_media(self, body, remote_ip, [item.codec for item in formats],
                                                 inbound["nat_mode"] if side == 0 else outbound.video_nat_mode)
            video_changed = offered_video is not None and (
                previous_video is None or (offered_video.ip, offered_video.port, offered_video.rtcp)
                != (previous_video.ip, previous_video.port, previous_video.rtcp)
            )
            if not session.legs and (not body or direction != "sendrecv" or (*peer, codec, payload_type) != selected or video_changed):
                if side == 0:
                    if not self.reanchor_transparent_call(outbound, session.stopped):
                        send(answer("488 Not Acceptable Here"))
                        return
                    session.media_parameters[1] = (
                        outbound.remote_media_ip, outbound.remote_media_port, outbound.negotiated_codec, outbound.negotiated_payload_type,
                    )
                else:
                    anchored = self.reanchor_transparent_inbound(inbound)
                    if anchored is None:
                        send(answer("488 Not Acceptable Here"))
                        return
                    session.media_parameters[0] = anchored
                with session.media_lock:
                    session.legs = [
                        transparent.MediaLeg(session.socket, *session.media_parameters[0], inbound["remote_sip_ip"]),
                        transparent.MediaLeg(outbound.rtp_socket, *session.media_parameters[1], outbound.remote_sip_ip),
                    ]
            if session.legs:
                session.update_leg(side, peer, codec, payload_type, direction)
                media_ip, media_port = inbound["anchor"] if side == 0 else (outbound.advertised_media_ip, outbound.advertised_media_port)
            else:
                media_ip, media_port = session.media_parameters[1 - side][:2]
            session.media_parameters[side] = (*peer, codec, payload_type)
            if side == 0:
                inbound.update(codec=codec, codec_payload_type=payload_type, remote_sip_port=addr[1], transport=transport, conn=conn)
                contact = self.get_first(headers, "Contact")
                if contact:
                    inbound["contact"] = self.normalize_dialog_contact(contact, *addr[:2], transport=transport, nat_mode=inbound["nat_mode"])
            else:
                outbound.remote_media_ip, outbound.remote_media_port = peer
                outbound.negotiated_codec, outbound.negotiated_payload_type = codec, payload_type
                outbound.remote_sip_port, outbound.transport, outbound.conn = addr[1], transport, conn
                outbound.remote_contact = self.get_first(headers, "Contact") or outbound.remote_contact
            session.sdp_versions[side] += 1
            answer_direction = {"sendonly": "recvonly", "recvonly": "sendonly", "inactive": "inactive"}.get(direction, "sendrecv")
            answer_video = video.local_offer(leg) if not body else None
            if leg and body:
                remote_video = other.remote if other else None
                if offered_video:
                    answer_video = self.call_video_answer(
                        offered_video, leg, [remote_video], outbound.video_require_both,
                        remote_video if not session.legs else None,
                    )
                else:
                    leg.set_remote(None)
            sdp = self.build_invite_sdp(
                media_ip, media_port if port else 0, disable_video=has_video, direction=answer_direction,
                offer_body=body, video_media=answer_video,
                codec_names=[codec], payload_type_overrides={codec: payload_type},
                sdp_version=session.sdp_versions[side],
            )
            if not body:
                session.pending_sdp_answers[side] = (sequence, time.monotonic() + 32, answer_video)
            response = answer("200 OK", sdp)
            session.reinvite_responses[side] = (sequence, response)
            send(response)
        except Exception as exc:
            print_developer_log(f"Transparent SIP re-INVITE failed on leg {side}: {exc}")
            send(answer("500 Media negotiation failed"))
        finally:
            session.active_reinvite = None
            session.reinvite_lock.release()

    def transparent_reinvite_ack(self, session, side, headers, body, addr):
        if side not in session.pending_sdp_answers:
            return
        with session.reinvite_lock:
            pending = session.pending_sdp_answers.get(side)
            if not pending:
                return
            match = re.fullmatch(r"(\d+)\s+ACK", self.get_first(headers, "CSeq").strip(), re.I)
            if not match or int(match.group(1)) != pending[0]:
                return
            del session.pending_sdp_answers[side]
            if body and session.legs:
                offer = pending[2]
                if offer:
                    leg = session.video_leg if side == 0 else session.outbound.video_leg
                    remote = video.read_media(self, body, addr[0], [item.codec for item in offer.formats])
                    leg.set_remote(video.accept_answer(offer, remote))
                previous_ip, previous_port, codec, _ = session.media_parameters[side]
                ip, port, _, selected, payload_type = self.parse_sdp_offer(body, addr[0], codec_preferences=[codec])
                if port is not None and selected == codec:
                    disabled = port == 0 or self.sdp_audio_connection_ip(body) == "0.0.0.0"
                    peer = (previous_ip, previous_port) if disabled else (ip, port)
                    direction = "inactive" if disabled else self.transparent_sdp_direction(body)
                    session.update_leg(side, peer, codec, payload_type, direction)
                    session.media_parameters[side] = (*peer, codec, payload_type)

    def build_bye(self, call):
        target = self.bye_network_target(call)
        call["bye_target_ip"], call["bye_target_port"], call["bye_target_transport"] = target
        return self.build_inbound_dialog_request(call, "BYE", target[2])

    def build_inbound_dialog_request(self, call, method, target_transport, extra_headers=()):
        from_h = call["to_h"]
        to_h = call["from_h"]
        call_id = call["call_id"]
        uri = self.sip_uri_from_header(call.get("contact"))
        if not uri:
            uri = f"sip:{call['remote_sip_ip']}:{call['remote_sip_port']}"
        local_sip_ip = call.get("local_sip_ip") or call["local_ip"]
        local_port = self.active_port or call.get("local_sip_port") or 5060
        local_cseq = int(call.get("local_cseq", 2) or 2)
            
        lines = [
            f"{method} {uri} SIP/2.0",
            f"Via: SIP/2.0/{target_transport.upper()} {local_sip_ip}:{local_port};branch=z9hG4bK{uuid.uuid4().hex[:10]}{self.sip_via_params(target_transport)}",
            f"From: {from_h}",
            f"To: {to_h}",
            f"Call-ID: {call_id}",
            f"CSeq: {local_cseq} {method}",
            "Max-Forwards: 70",
            f"Contact: <sip:OpenPagingServer@{local_sip_ip}:{local_port};{self.sip_contact_transport_param(target_transport)}>",
        ]
        
        for rr in call.get("record_routes", []):
            lines.append(f"Route: {rr}")
        lines.extend(extra_headers)
            
        lines.extend([
            "User-Agent: OpenPagingServer",
            "Content-Length: 0"
        ])
        return "\r\n".join(lines) + "\r\n\r\n"

    def send_provisional_response(self, headers, status, source_ip, source_port, transport="udp", conn=None, local_ip=None, local_port=None):
        try:
            response = self.build_response(
                headers,
                status,
                local_ip=local_ip,
                local_port=local_port,
                transport=transport,
            )
            data = response.encode("utf-8")
            if transport in {"tcp", "tls"} and conn is not None:
                conn.sendall(data)
            elif self.udp_sock is not None:
                self.udp_sock.sendto(data, (source_ip, int(source_port)))
        except Exception:
            pass

    def send_packet_to_call(self, call, packet):
        data = packet.encode("utf-8")
        is_bye = packet.startswith("BYE ")
        transport = call.get("bye_target_transport") if is_bye else call.get("transport")
        addr = (
            call.get("bye_target_ip") if is_bye and call.get("bye_target_ip") else call["remote_sip_ip"],
            call.get("bye_target_port") if is_bye and call.get("bye_target_port") else call["remote_sip_port"],
        )
        if transport in {"tcp", "tls"} and call["conn"]:
            try:
                call["conn"].sendall(data)
            except:
                pass
        elif transport in {"tcp", "tls"}:
            try:
                with socket.create_connection(addr, timeout=2) as raw_sock:
                    if transport == "tls":
                        context = ssl.create_default_context()
                        with context.wrap_socket(raw_sock, server_hostname=str(addr[0])) as tls_sock:
                            tls_sock.sendall(data)
                    else:
                        raw_sock.sendall(data)
            except:
                pass
        elif self.udp_sock:
            try:
                self.udp_sock.sendto(data, addr)
            except:
                pass

    def finish_call(self, call_id):
        with self.lock:
            call = self.calls.get(call_id)
            if call is None or call.get("supervision_ending"):
                return
            supervision = call.pop("disa_supervision", None)
            if supervision is None:
                self.calls.pop(call_id)
            else:
                call["supervision_ending"] = True

        if supervision is not None:
            frequency, media_socket = supervision
            session = call["session"]
            target_ip = getattr(session, "target_ip", None) or getattr(session, "remote_ip", None) or call["remote_media_ip"]
            target_port = getattr(session, "target_port", None) or getattr(session, "remote_port", None) or call["remote_media_port"]
            try:
                session.stop()
                self.play_disa_disconnect(call, frequency, media_socket, target_ip, target_port)
            except Exception as exc:
                print_developer_log(f"DISA disconnect supervision failed ({type(exc).__name__})")
            finally:
                try:
                    media_socket.close()
                except OSError:
                    pass
            with self.lock:
                if self.calls.get(call_id) is not call:
                    return
                self.calls.pop(call_id)

        transparent.update_call_detail_record(
            self.connect_db, call.get("cdr_id"),
            status="completed" if call.get("cdr_answered") else "missed", ended=True,
        )
        try:
            if call.get("ringing"):
                self.send_packet_to_call(call, self.intercom_response(call, "480 Temporarily Unavailable"))
            else:
                self.send_packet_to_call(call, self.build_bye(call))
        except Exception:
            pass
        if supervision is None:
            try:
                call["session"].stop()
            except Exception:
                pass

    def play_disa_disconnect(self, call, frequency, media_socket, target_ip, target_port):
        silence = b"\xff" * 160
        frames = chain_generators(
            (silence for _ in range(5)),
            generate_supervision_beeps(frequency, disconnect=True),
            (silence for _ in range(50)),
        )
        session = RTPSession(target_ip, target_port, payload_generator=frames, rtp_socket=media_socket)
        self.set_session_codec(session, call["codec"], call["codec_payload_type"])
        session.stop_event = call["disa_supervision_cancel"]
        session.run()

    def finish_early_media(self, call_id):
        with self.lock:
            call = self.calls.pop(call_id, None)
        if call is not None:
            transparent.update_call_detail_record(
                self.connect_db, call.get("cdr_id"), status="completed", ended=True,
            )
            try:
                status = call.get("early_media_status", "404 Not Found")
                response = self.build_response(
                    call["headers"],
                    status,
                    local_ip=call.get("local_sip_ip") or call["local_ip"],
                    local_port=call.get("local_sip_port"),
                    transport=call["transport"],
                    call_tag=call["local_tag"],
                )
                self.send_packet_to_call(call, response)
            except:
                pass

    def start_tone(self, call_id):
        with self.lock:
            call = self.calls.get(call_id)
            if call is None:
                return
            self.activate_call_media(call, run_on_start=True)

    def disa_answer_beeps(self, call, session):
        frequency = call.get("disa_supervision_frequency")
        if not frequency:
            return ()
        with self.lock:
            if (self.calls.get(call["call_id"]) is not call or call["session"] is not session
                    or call.get("disa_answered") or call.get("supervision_ending")):
                return ()
            call["disa_answered"] = True
            try:
                media_socket = self.session_media_socket(session).dup()
            except OSError as exc:
                print_developer_log(f"Could not retain DISA supervision RTP socket ({type(exc).__name__})")
            else:
                call["disa_supervision"] = frequency, media_socket
                call["disa_supervision_cancel"] = threading.Event()
        return generate_supervision_beeps(frequency)

    def stop_call(self, call_id, *, remote_hangup=False):
        with self.lock:
            call = self.calls.pop(call_id, None)
        if call is not None:
            if remote_hangup and hasattr(call["session"], "on_remote_hangup"):
                call["session"].on_remote_hangup()
            self.stop_inbound_call_media(call)

    def stop_inbound_call_media(self, call):
        transparent.update_call_detail_record(
            self.connect_db, call.get("cdr_id"),
            status="completed" if call.get("cdr_answered") else "missed", ended=True,
        )
        cancel = call.get("disa_supervision_cancel")
        if cancel is not None:
            cancel.set()
        supervision = call.pop("disa_supervision", None)
        if supervision is not None:
            supervision[1].close()
        call["session"].stop()

    def parse_trigger(self, trigger):
        trigger_str = str(trigger).strip() if trigger is not None else ""
        parsed_trigger = trigger_str
        arg = None
        if ":" in trigger_str:
            parsed_trigger, arg = trigger_str.split(":", 1)
            parsed_trigger = parsed_trigger.strip().lower()
            arg = arg.strip()
        else:
            parsed_trigger = trigger_str.lower()
        if parsed_trigger.startswith("%23"):
            parsed_trigger = "#" + parsed_trigger[3:]
        return parsed_trigger, arg

    def build_trigger_result(self, trigger, user, headers, call_id, origin, groups, speaker_caller=None):
        generator = None
        early_media_status = None
        session_class = None
        on_start = None

        parsed_trigger, arg = self.parse_trigger(trigger)
            
        if parsed_trigger == "intercom":
            from sip.intercom import session_type
            return session_type(RTPSession, self, arg or "", speaker_caller), None, None, None
        if parsed_trigger in loaded_triggers:
            sender = speaker_caller["cid"] if speaker_caller else self.caller_id_from_headers(headers)
            if speaker_caller and parsed_trigger in ("page", "message", "manualbell"):
                sender = speaker_caller.get("sender") or sender
            if parsed_trigger == "page":
                page_group = groups or (user if arg == "valet" else arg or user)
                res = loaded_triggers[parsed_trigger](arg, group=page_group, sender=sender)
            elif parsed_trigger == "panic":
                identity = speaker_caller or self.caller_identity_from_headers(headers)
                res = loaded_triggers[parsed_trigger](arg, group=groups, sender=sender, sender_context=identity)
            elif parsed_trigger == "message" and groups:
                res = loaded_triggers[parsed_trigger](f"{groups}|{arg}", sender=sender)
            elif parsed_trigger == "disa":
                _, allow_outbound = sip_routes.disa_options(arg)
                res = loaded_triggers[parsed_trigger](
                    arg,
                    load_extensions=lambda: self.get_disa_extensions(user, origin, allow_outbound),
                    route_extension=lambda session, extension: self.route_disa_extension(
                        call_id, session, extension, allow_outbound,
                    ),
                )
            else:
                try:
                    res = loaded_triggers[parsed_trigger](arg, sender=sender)
                except TypeError:
                    res = loaded_triggers[parsed_trigger](arg)
            session_class = res.get("session_class")
            generator = res.get("generator")
            on_start = res.get("on_start")
            early_media_status = res.get("early_media_status")
        else:
            early_media_status = "503 Service Unavailable"
            generator = chain_generators(generate_wav("./audio/503.wav"), generate_wav("./audio/unrecognized_trigger.wav"))

        if session_class is None:
            session_class = RTPSession

        return session_class, generator, on_start, early_media_status

    def make_media_session(self, session_class, remote_media_ip, remote_media_port, generator, call_id, early_media_status, media_socket=None):
        session = None
        media_bound = False
        allocated_socket = None
        finish_callback = lambda cid=call_id: self.finish_early_media(cid) if early_media_status else self.finish_call(cid)
        if session_class.__name__ == "RTPSession" or getattr(session_class, "accepts_rtp_socket", False):
            rtp_socket = media_socket
            if rtp_socket is None:
                rtp_socket = self.bind_rtp_socket()
                allocated_socket = rtp_socket
            try:
                session = session_class(
                    remote_media_ip,
                    remote_media_port,
                    payload_generator=generator,
                    on_finish=finish_callback,
                    rtp_socket=rtp_socket,
                )
                media_bound = True
                allocated_socket = None
            except TypeError:
                if allocated_socket is not None:
                    try:
                        allocated_socket.close()
                    except Exception:
                        pass
                    allocated_socket = None
                session = session_class(
                    remote_media_ip,
                    remote_media_port,
                    generator,
                    on_finish=finish_callback,
                )
                if media_socket is not None:
                    self.attach_session_media_socket(session, media_socket)
                    media_bound = True
        else:
            try:
                session = session_class(
                    remote_media_ip,
                    remote_media_port,
                    generator=generator,
                    on_finish=finish_callback,
                )
            except TypeError:
                session = session_class(
                    remote_media_ip,
                    remote_media_port,
                    generator,
                    on_finish=finish_callback,
                )
        if session is not None and not media_bound:
            if media_socket is not None:
                self.attach_session_media_socket(session, media_socket)
            else:
                self.bind_session_media(session)
        if allocated_socket is not None:
            try:
                allocated_socket.close()
            except Exception:
                pass
        if hasattr(session, "change_hold"):
            session.inbound_id = call_id
        return session

    def connected_identity(self, call, extension):
        host = call.get("local_sip_ip") or call["local_ip"]
        uri = f"<sip:{urllib.parse.quote(extension, safe='*')}@{host}>"
        if provisioning.PHONE_KEY_ADDRESS.fullmatch(extension):
            uri = f"<sip:{host}>"
        name = " ".join(str(call.get("speaker_name") or "").splitlines()).strip()
        if not name:
            return uri
        display = name.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{display}" {uri}'

    def speaker_identity_headers(self, call):
        if not call.get("speaker_name"):
            return []
        identity = self.connected_identity(call, call["user"])
        return [f"P-Asserted-Identity: {identity}", f"Remote-Party-ID: {identity};party=called;screen=yes;privacy=off"]

    def disa_connected_line_update(self, call, extension):
        identity = self.connected_identity(call, extension)
        supported = ",".join(self.get_all(call["headers"], "Supported")).lower()
        if "from-change" in {option.strip() for option in supported.split(",")}:
            call["to_h"] = f"{identity};tag={call['local_tag']}"
        target_ip, target_port, transport = self.bye_network_target(call)
        peer = dict(call, remote_sip_ip=target_ip, remote_sip_port=target_port, transport=transport)
        packet = self.build_inbound_dialog_request(
            call, "UPDATE", transport, extra_headers=(f"P-Asserted-Identity: {identity}",),
        )
        call["local_cseq"] += 1
        return peer, packet

    def route_disa_extension(self, call_id, session, extension, allow_outbound):
        with self.lock:
            call = self.calls.get(call_id)
            if call is None or call.get("session") is not session:
                return False
            origin = call.get("dialplan_origin")
        caller = {}

        status, trigger, passcode, groups, speaker_name = self.get_endpoint_trigger(
            extension, origin, caller, disa_outbound=allow_outbound,
        )
        if status != "found":
            return False
        trigger_name, _ = self.parse_trigger(trigger)
        if trigger_name not in loaded_triggers and trigger_name not in {"wakeup", "intercom"}:
            return False
        if trigger_name == "wakeup" and not wakeup.enabled(self.connect_db):
            return False
        with self.lock:
            call = self.calls.get(call_id)
            if caller and call and call.get("session") is session:
                call["speaker_caller"] = caller
        return self.replace_inbound_trigger(call_id, session, trigger, extension, passcode, groups, speaker_name)

    def password_success(self, call_id, session):
        with self.lock:
            call = self.calls.get(call_id)
            if call is None or call["session"] is not session:
                return
            trigger, user = call["trigger"], call["user"]
        self.replace_inbound_trigger(call_id, session, trigger, user, groups=call.get("trigger_groups"), speaker_name=call.get("speaker_name"))

    def replace_inbound_trigger(self, call_id, old_session, trigger, user, passcode=None, groups=None, speaker_name=None):
        connected_line = None
        try:
            with self.lock:
                call = self.calls.get(call_id)
                if call is None or call["session"] is not old_session:
                    return False
            trigger_name, trigger_arg = self.parse_trigger(trigger)
            passcode = str(passcode or "").strip()
            wakeup_call = trigger_name == "wakeup"
            wakeup_context = self.wakeup_session_context(
                trigger_arg, call["headers"], call["remote_sip_ip"], call["remote_sip_port"],
                call["transport"], call["conn"], call.get("client_trunk_id"), call.get("speaker_caller"),
            ) if wakeup_call else None
            if not passcode and not wakeup_call:
                session_class, generator, on_start, _ = self.build_trigger_result(
                    trigger, user, call["headers"], call_id, call.get("dialplan_origin"), groups, call.get("speaker_caller"),
                )

            with self.lock:
                if self.calls.get(call_id) is not call or call["session"] is not old_session:
                    return False
                media_socket = old_session.socket
                target_ip, target_port = old_session.target_ip, old_session.target_port
                if passcode or wakeup_call:
                    session = self.make_passcode_session(
                        call_id, target_ip, target_port, passcode, media_socket, wakeup_context,
                    )
                    on_start = None
                else:
                    session = self.make_media_session(
                        session_class, target_ip, target_port, generator, call_id, None,
                        media_socket=media_socket,
                    )
                if isinstance(session, RTPSession):
                    session.inherit_dtmf_event(old_session)
                if isinstance(session, EchoRTPSession):
                    session.signaling_ip = call["remote_sip_ip"]
                    if isinstance(old_session, PasscodeRTPSession):
                        session.video_leg = old_session.video_leg
                        old_session.video_leg = None
                old_session.socket = None
                old_session.on_finish = None
                old_session.stop_event.set()
                self.set_session_rtp_latching(session, call.get("rtp_latching_enabled", False))
                self.set_session_rtp_paused(session, old_session.rtp_paused)
                self.set_session_codec(session, call["codec"], call["codec_payload_type"])
                call.update(session=session, on_start=on_start, early_media_status=None,
                            started=True, on_start_ran=True, trigger=trigger, user=user, trigger_groups=groups, speaker_name=speaker_name)
                if not isinstance(old_session, PasscodeRTPSession):
                    connected_line = self.disa_connected_line_update(call, user)
            if connected_line:
                self.send_packet_to_call(*connected_line)
            try:
                self.run_trigger_preflight(session, play_failure_tone=True)
            except Exception:
                traceback.print_exc()
                self.finish_call(call_id)
                return True
            if trigger_name != "panic" and call.get("disa_supervision_frequency"):
                if wakeup_call or trigger_name == "intercom" and not passcode:
                    session.on_answer = lambda: self.disa_answer_beeps(call, session)
                elif not passcode and trigger_name != "disa":
                    answer = self.disa_answer_beeps(call, session)
                    if isinstance(session, RTPSession):
                        session.payload_generator = chain_generators(answer, session.payload_generator)
                    else:
                        session.answer_beeps = answer
            with self.lock:
                if self.calls.get(call_id) is call:
                    call["started"] = False
                    call["on_start_ran"] = False
                    self.activate_call_media(call)
            return True
        except Exception:
            traceback.print_exc()
            if isinstance(old_session, PasscodeRTPSession) or old_session.stop_event.is_set():
                self.finish_call(call_id)
                return True
            return False

    def wakeup_session_context(self, trunk, headers, source_ip, source_port, transport, conn, client_trunk_id, speaker_caller=None):
        from_uri = self.sip_uri_from_header(self.get_first(headers, "From") or self.get_first(headers, "f"))
        privacy = self.get_first(headers, "Privacy") or ""
        caller = "" if "id" in privacy.lower().split(";") else self.request_user_from_uri(from_uri)
        if speaker_caller:
            caller = speaker_caller["cid"]
        if trunk in (None, "", wakeup.ORIGIN_TRUNK):
            try:
                trunk = self.inbound_trunk_id(headers, source_ip, source_port, transport, conn, client_trunk_id)
            except pymysql.MySQLError as exc:
                print_developer_log(f"Wake-up origin trunk lookup failed ({type(exc).__name__})")
                trunk = None
        return {"trunk": trunk, "caller": caller}

    def make_passcode_session(self, call_id, target_ip, target_port, passcode, media_socket, wakeup_context=None):
        session_type = WakeupRTPSession if wakeup_context is not None else PasscodeRTPSession
        return session_type(
            target_ip, target_port, passcode, self, call_id,
            on_success=None if wakeup_context is not None else lambda session: self.password_success(call_id, session),
            on_failure=lambda: self.password_failure(call_id),
            on_finish=lambda: self.finish_call(call_id),
            rtp_socket=media_socket,
            **(wakeup_context or {}),
        )

    def password_failure(self, call_id):
        self.finish_call(call_id)

    def direct_refresh(self, headers, body, source, transport, local_ip, local_port, tag, remote, target, signaling_ip=None,
                       video_leg=None, video_peer=None, require_both=False):
        ip, port, payloads = remote
        valid = source == (signaling_ip or ip)
        has_video = False
        answer_video = None
        if body:
            media, audio_port, has_video, codec, payload = self.parse_sdp_offer(body, source, codec_preferences=list(payloads))
            valid = (valid and self.sdp_audio_connection_ip(body) == media == ip and audio_port == port
                     and not self.sdp_offer_is_hold(body) and payloads.get(codec) == payload)
            if valid and video_leg and video_peer and video_peer.remote:
                previous = video_leg.remote
                far = video_peer.remote
                incoming = video.read_media(self, body, source, [item.codec for item in far.formats])
                if incoming and previous and (incoming.ip, incoming.port, incoming.rtcp) == (
                    previous.ip, previous.port, previous.rtcp
                ):
                    answer_video = self.call_video_answer(incoming, video_leg, [far], require_both, far)
                elif incoming:
                    valid = False
        answer = self.build_invite_sdp(
            target[0], target[1], disable_video=has_video, offer_body=body, video_media=answer_video, codec_names=list(payloads), payload_type_overrides=payloads,
        ) if valid else ""
        return self.build_response(
            headers, "200 OK" if valid else "488 Not Acceptable Here", body=answer,
            local_ip=local_ip, local_port=local_port, transport=transport, call_tag=tag,
        )

    def handle_reinvite(self, method, headers, body, source_ip, source_port, transport="udp", conn=None, trusted=False):
        call_id = self.get_first(headers, "Call-ID")
        if not call_id:
            return self.build_response(headers, "400 Bad Request")
        if not trusted and not self.ip_allowed(method, source_ip, headers=headers):
            if self.note_unauthorized_attempt(source_ip, method, conn=conn):
                return None
            nonce = uuid.uuid4().hex
            return self.build_response(headers, "401 Unauthorized", extra_headers=[f'WWW-Authenticate: Digest realm="OpenPagingServer", nonce="{nonce}", algorithm=MD5, qop="auth"'])

        with self.lock:
            call = self.calls.get(call_id)
            if call is None:
                return self.build_response(headers, "481 Call/Transaction Does Not Exist")
            session = call["session"]
            nat_mode = call.get("nat_mode")

        hold = self.sdp_offer_is_hold(body) if body else False
        device_hold = False
        if hasattr(session, "change_hold") and body:
            if hold or session.caller_held:
                if source_ip != call["remote_sip_ip"]:
                    return self.build_response(headers, "403 Forbidden")
                origin = self.fetch_trunk_row(call.get("dialplan_origin")) or {}
                device_hold = origin.get("speaker_delay") is not None and origin.get("device_kind") in moh.KINDS
                if device_hold:
                    session.change_hold(None, hold)
        if getattr(session, "direct_target", None) and not session.switching:
            return self.direct_refresh(
                headers, body, source_ip, transport, call["local_sip_ip"], call["local_sip_port"],
                call["local_tag"], session.direct_offer, session.direct_target, call["remote_sip_ip"],
                session.video_leg, session.direct_peer.video_leg, session.video_require_both,
            )

        cucm_narrowband = bool(call.get("cucm_narrowband")) and self.platform_specific_optimizations_enabled() and self.platform_specific_optimizations_enabled()
        codec_preferences = self.cucm_intercept_codecs() if cucm_narrowband else None

        hold_behavior = self.sip_trunk_hold_behavior(source_ip, headers) if hold and not device_hold else "passrtp"
        remote_media_ip, remote_media_port, has_video, negotiated_codec, negotiated_payload_type = self.parse_sdp_offer(
            body,
            source_ip,
            nat_mode=nat_mode,
            codec_preferences=codec_preferences,
        ) if body else (None, None, False, "PCMU", 0)
        rtp_latching_enabled = self.sdp_media_needs_latching(body, source_ip, nat_mode=nat_mode) if body else False

        with self.lock:
            call = self.calls.get(call_id)
            if call is None:
                return self.build_response(headers, "481 Call/Transaction Does Not Exist")
            session = call["session"]
            call["remote_sip_ip"] = source_ip
            call["remote_sip_port"] = source_port
            call["transport"] = transport
            call["conn"] = conn
            call["cucm_narrowband"] = cucm_narrowband
            call["cseq"] = self.get_first(headers, "CSeq")
            contact = self.get_first(headers, "Contact")
            if contact:
                call["contact"] = self.normalize_dialog_contact(
                    contact,
                    source_ip,
                    source_port,
                    transport=transport,
                    nat_mode=call.get("nat_mode"),
                )
            record_routes = self.get_all(headers, "Record-Route")
            if record_routes:
                call["record_routes"] = record_routes
            if remote_media_ip and remote_media_port and remote_media_port > 0:
                call["remote_media_ip"] = remote_media_ip
                call["remote_media_port"] = remote_media_port
                call["has_video"] = has_video
                call["codec"] = negotiated_codec
                call["codec_payload_type"] = negotiated_payload_type
                call["rtp_latching_enabled"] = rtp_latching_enabled
                self.set_session_media_target(session, remote_media_ip, remote_media_port)
                self.set_session_rtp_latching(session, rtp_latching_enabled)
                self.set_session_codec(session, negotiated_codec, negotiated_payload_type)
            elif body and has_video:
                call["has_video"] = True

            if hold:
                call["held"] = True
                call["hold_behavior"] = hold_behavior
                if device_hold:
                    self.set_session_rtp_paused(session, False)
                    answer_direction = "recvonly" if self.transparent_sdp_direction(body) == "sendonly" else "inactive"
                elif hold_behavior == "pausertp":
                    self.set_session_rtp_paused(session, True)
                    answer_direction = "recvonly"
                elif hold_behavior == "endcall":
                    self.set_session_rtp_paused(session, True)
                    answer_direction = "inactive"
                else:
                    self.set_session_rtp_paused(session, False)
                    answer_direction = "sendrecv"
            else:
                call["held"] = False
                call["hold_behavior"] = "passrtp"
                self.set_session_rtp_paused(session, False)
                answer_direction = "sendrecv"

            local_ip = call["local_ip"]
            local_port = call["local_port"]
            disable_video = call.get("has_video", False)
            local_tag = call.get("local_tag")
            version = 1
            if hasattr(session, "change_hold"):
                session.sdp_versions[0] += 1
                version = session.sdp_versions[0]

        answer_video = None
        leg = getattr(session, "video_leg", None)
        echo = isinstance(session, EchoRTPSession)
        guarded_echo = isinstance(session, PasscodeRTPSession) and self.parse_trigger(call.get("trigger"))[0] == "#echotest"
        if echo or guarded_echo:
            if body:
                if echo:
                    session.signaling_ip = source_ip
                    session.set_audio_offer(body)
                answer_video = self.echo_video_answer(
                    session, body, source_ip, call["dialplan_origin"], nat_mode, call["local_sip_ip"], transport,
                )
            else:
                negotiated_codec, negotiated_payload_type = call["codec"], call["codec_payload_type"]
                answer_video = video.local_offer(leg)
        elif body and leg:
            original = session.incoming_video
            offered = video.read_media(self, body, source_ip, [item.codec for item in original.formats], nat_mode)
            if not offered:
                leg.set_remote(None)
            elif getattr(session, "video_asset", None):
                answer_video = session.asset_video_answer(offered, session.video_require_both)
            else:
                peers = [peer.video_leg.remote for peer in session.participants.copy() if peer.video_leg]
                answer_video = self.call_video_answer(offered, leg, peers, session.video_require_both)

        sdp = self.build_invite_sdp(
            local_ip,
            local_port,
            sdp_version=version,
            disable_video=disable_video,
            offer_body=body,
            video_media=answer_video,
            telephone_event_payload=getattr(session, "telephone_event_payload", 101),
            direction=answer_direction,
            codec_names=[negotiated_codec],
            payload_type_overrides={negotiated_codec: negotiated_payload_type},
        )
        response = self.build_response(
            headers,
            "200 OK",
            body=sdp,
            local_ip=call.get("local_sip_ip") or local_ip,
            local_port=call.get("local_sip_port"),
            transport=transport,
            call_tag=local_tag,
        )
        if hasattr(session, "change_hold"):
            call["invite_response"] = response
        if hold and hold_behavior == "endcall":
            self.schedule_finish_call(call_id)
        return response

    def inbound_trunk_id(self, headers, source_ip, source_port, transport, conn, client_trunk_id):
        if client_trunk_id is not None:
            return str(client_trunk_id)
        username = self.extract_username_from_auth(headers)
        if not (username and self.ip_allowed("INVITE", source_ip, headers=headers, allow_ip=False)):
            with self.lock:
                registered = [
                    name for name, (route, state) in self.registration_peers.items()
                    if self.registrations.get(name, 0) > time.time()
                    and (route["host"], route["port"], route["transport"]) == (source_ip, source_port, transport)
                    and (transport == "udp" or state["conn"] is conn)
                ]
            username = registered[0] if len(registered) == 1 else None
        if username:
            trunk = freepbx.virtual_trunk()
            if trunk and username == trunk["username"]:
                if source_ip == trunk["ipaddr"] and self.ip_allowed("INVITE", source_ip, headers=headers, allow_ip=False):
                    return freepbx.TRUNK
                return None
            with self.connect_db() as database, database.cursor() as cursor:
                cursor.execute("SELECT id FROM `sip-trunks` WHERE auth='USERPASS' AND username=%s LIMIT 2", (username,))
                rows = cursor.fetchall()
            return str(rows[0][0]) if len(rows) == 1 else None
        with self.outbound_lock:
            matches = {
                str(key) for key, state in self.outbound_trunks.items()
                if source_ip in (state.get("trusted_ips") or set())
            }
        with self.connect_db() as database, database.cursor() as cursor:
            cursor.execute("SELECT id, ipaddr FROM `sip-trunks` WHERE auth='IP'")
            matches.update(str(key) for key, address in cursor.fetchall()
                           if address not in {"0.0.0.0", "0.0.0.0/0", "::/0"} and auth.ip_match(source_ip, address))
        return next(iter(matches)) if len(matches) == 1 else None

    def is_speaker_request(self, headers, field):
        username = self.extract_username_from_auth(headers)
        account = self.request_user_from_uri(self.get_first(headers, field))
        if any(str(value or "").lower().startswith(("ipspk-", "ata-")) for value in (username, account)):
            return True
        candidate = username or (account if field == "To" else "")
        if not str(candidate or "").isdigit():
            return False
        with self.connect_db() as db, db.cursor() as cur:
            cur.execute("SELECT id FROM `sip-trunks` WHERE username=%s AND speaker_delay IS NOT NULL", (candidate,))
            return bool(cur.fetchone())

    def handle_invite(self, method, uri, headers, body, source_ip, source_port, transport="udp", conn=None, trusted=False, client_trunk_id=None):
        call_id = self.get_first(headers, "Call-ID")
        if not call_id:
            return self.build_response(headers, "400 Bad Request")
        with self.lock:
            existing_call = call_id in self.calls
        if existing_call:
            response = self.handle_reinvite(method, headers, body, source_ip, source_port, transport=transport, conn=conn, trusted=trusted)
            return response
        speaker = client_trunk_id is None and self.is_speaker_request(headers, "From")
        if (speaker or not trusted) and not self.ip_allowed(method, source_ip, headers=headers, allow_ip=not speaker):
            trunk = freepbx.virtual_trunk()
            local_challenge = (trunk and source_ip == trunk["ipaddr"]
                               and self.request_user_from_uri(self.get_first(headers, "From")) == trunk["username"]
                               and not self.get_first(headers, "Authorization"))
            if not local_challenge and self.note_unauthorized_attempt(source_ip, method, conn=conn):
                return None
            nonce = uuid.uuid4().hex
            return self.build_response(headers, "401 Unauthorized", extra_headers=[f'WWW-Authenticate: Digest realm="OpenPagingServer", nonce="{nonce}", algorithm=MD5, qop="auth"'])
        if not trusted:
            self.mark_authorized_trunk_seen(method, source_ip, headers, transport=transport)
        nat_mode = self.sip_nat_mode()
        user = self.request_user_from_uri(uri)
        
        try:
            origin = self.inbound_trunk_id(headers, source_ip, source_port, transport, conn, client_trunk_id)
        except pymysql.MySQLError:
            return self.build_response(headers, "503 SIP routing database unavailable")
        if not origin:
            return self.build_response(headers, "403 Ambiguous or unknown SIP origin")
        speaker_caller = {}
        if origin == freepbx.TRUNK:
            nat_mode = "no"
            request = freepbx.SOURCE_URI.fullmatch(user)
            if not request:
                return self.build_response(headers, "404 Not Found")
            source, user = request.groups()
            origin = freepbx.ORIGIN_PREFIX + source
            if freepbx.access_for(origin) == ():
                return self.build_response(headers, "403 FreePBX extension has no access")
            speaker_caller = freepbx.inbound_caller(source)
        db_status, trigger, passcode, trigger_groups, speaker_name = self.get_endpoint_trigger(user, origin, speaker_caller)
        if provisioning.PHONE_KEY_ADDRESS.fullmatch(user) and db_status == "not_found":
            return self.build_response(headers, "404 Not Found", transport=transport)
        if db_status == "unavailable":
            return self.build_response(headers, "480 Temporarily Unavailable", transport=transport)
        trigger_name, trigger_arg = self.parse_trigger(trigger)
        if trigger_name == night_ringer.MODULE:
            if speaker or not str(trigger_arg or "").isdecimal():
                return self.build_response(headers, "404 Not Found")
            try:
                return self.night_ringers.invite_extension(
                    self, trigger_arg, headers, (source_ip, source_port), transport, conn,
                )
            except pymysql.MySQLError:
                return self.build_response(headers, "503 SIP routing database unavailable")
        disa_frequency = None
        if trigger_name == "disa":
            frequency, _ = sip_routes.disa_options(trigger_arg)
            if frequency:
                disa_frequency = int(frequency)
        wakeup_call = trigger_name == "wakeup"
        if wakeup_call and not wakeup.enabled(self.connect_db):
            return self.build_response(headers, "404 Not Found")
        cucm_peer = self.platform_specific_optimizations_enabled() and self.cisco_cucm_headers(headers)
        cucm_narrowband = False
        codec_preferences = None

        generator = None
        early_media_status = None
        session_class = None
        on_start = None

        if db_status == "not_found":
            early_media_status = "404 Not Found"
            generator = generate_wav("./audio/404.wav")
        elif db_status == "error":
            early_media_status = "503 Service Unavailable"
            generator = chain_generators(generate_wav("./audio/503.wav"), generate_wav("./audio/database_error.wav"))
        else:
            passcode_str = str(passcode).strip() if passcode is not None else ""
            if passcode_str or wakeup_call:
                remote_media_ip, remote_media_port, has_video, negotiated_codec, negotiated_payload_type = self.parse_sdp_offer(
                    body,
                    source_ip,
                    nat_mode=nat_mode,
                    codec_preferences=codec_preferences,
                )
                rtp_latching_enabled = self.sdp_media_needs_latching(body, source_ip, nat_mode=nat_mode)
                if not remote_media_port:
                    return self.build_response(headers, "400 Bad Request")
                local_sip_ip, local_sip_port, local_media_ip = self.inbound_dialog_addresses(remote_media_ip, transport=transport, conn=conn, nat_mode=nat_mode)
                from_h = self.get_first(headers, "From")
                to_h = self.get_first(headers, "To")
                local_tag = uuid.uuid4().hex[:10]
                if "tag=" not in to_h.lower():
                    to_h = to_h + ";tag=" + local_tag
                contact = self.normalize_dialog_contact(
                    self.get_first(headers, "Contact"),
                    source_ip,
                    source_port,
                    transport=transport,
                    nat_mode=nat_mode,
                )
                try:
                    wakeup_context = self.wakeup_session_context(
                        trigger_arg, headers, source_ip, source_port, transport, conn, client_trunk_id, speaker_caller,
                    ) if wakeup_call else None
                    session = self.make_passcode_session(
                        call_id, remote_media_ip, remote_media_port, passcode_str,
                        self.bind_rtp_socket(), wakeup_context,
                    )
                except SipCongestionError as exc:
                    return self.build_503(headers, local_ip=local_sip_ip, local_port=local_sip_port, transport=transport, call_tag=local_tag, reason_text=str(exc))
                self.set_session_rtp_latching(session, rtp_latching_enabled)
                self.set_session_codec(session, negotiated_codec, negotiated_payload_type)
                local_media_ip, local_media_port = self.inbound_media_address_for_source(
                    self.session_media_socket(session),
                    remote_media_ip,
                    local_media_ip,
                    local_sip_ip,
                    transport=transport,
                    nat_mode=nat_mode,
                )
                cdr_id = transparent.start_call_detail_record(
                    self.connect_db, call_id, "inbound",
                    self.caller_identity_from_headers(headers).get("cid"), user,
                )
                with self.lock:
                    call = {
                        "session": session,
                        "started": False,
                        "headers": headers,
                        "remote_sip_ip": source_ip,
                        "remote_media_ip": remote_media_ip,
                        "remote_media_port": remote_media_port,
                        "remote_sip_port": source_port,
                        "local_ip": local_media_ip,
                        "local_port": local_media_port,
                        "local_sip_ip": local_sip_ip,
                        "local_sip_port": local_sip_port,
                        "from_h": from_h,
                        "to_h": to_h,
                        "local_tag": local_tag,
                        "call_id": call_id,
                        "cseq": self.get_first(headers, "CSeq"),
                        "local_cseq": 2,
                        "contact": contact,
                        "transport": transport,
                        "has_video": has_video,
                        "conn": conn,
                        "on_start": None,
                        "on_start_ran": True,
                        "early_media_status": None,
                        "rtp_latching_enabled": rtp_latching_enabled,
                        "record_routes": self.get_all(headers, "Record-Route"),
                        "trigger": trigger,
                        "disa_supervision_frequency": disa_frequency,
                        "user": user,
                        "client_trunk_id": client_trunk_id, "dialplan_origin": origin, "trigger_groups": trigger_groups, "speaker_name": speaker_name, "speaker_caller": speaker_caller,
                        "nat_mode": nat_mode,
                        "codec": negotiated_codec,
                        "codec_payload_type": negotiated_payload_type,
                        "cucm_narrowband": cucm_narrowband,
                        "cdr_id": cdr_id,
                        "cdr_answered": True,
                    }
                    self.calls[call_id] = call
                transparent.update_call_detail_record(
                    self.connect_db, call.get("cdr_id"), status="answered", answered=True,
                )
                self.prime_inbound_media_path(call)
                echo_video = self.echo_video_answer(
                    session, body, source_ip, origin, nat_mode, local_sip_ip, transport,
                ) if trigger_name == "#echotest" else None
                sdp = self.build_invite_sdp(
                    local_media_ip,
                    local_media_port,
                    disable_video=has_video,
                    offer_body=body,
                    video_media=echo_video,
                    codec_names=[negotiated_codec],
                    payload_type_overrides={negotiated_codec: negotiated_payload_type},
                )
                return self.build_response(
                    headers, "200 OK", body=sdp, local_ip=local_sip_ip, local_port=local_sip_port,
                    transport=transport, call_tag=local_tag,
                    extra_headers=["Supported: from-change"] if trigger_name == "disa" else self.speaker_identity_headers(call),
                )

            session_class, generator, on_start, early_media_status = self.build_trigger_result(trigger, user, headers, call_id, origin, trigger_groups, speaker_caller)

        cucm_narrowband = bool(cucm_peer and early_media_status)
        codec_preferences = self.cucm_intercept_codecs() if cucm_narrowband else None

        if session_class is None:
            session_class = RTPSession

        intercom_payloads = {}
        remote_media_ip, remote_media_port, has_video, negotiated_codec, negotiated_payload_type = self.parse_sdp_offer(
            body,
            source_ip,
            nat_mode=nat_mode,
            codec_preferences=codec_preferences, codec_payloads=intercom_payloads,
        )
        rtp_latching_enabled = self.sdp_media_needs_latching(body, source_ip, nat_mode=nat_mode)
        if not remote_media_port:
            return self.build_response(headers, "400 Bad Request")
        
        local_sip_ip, local_sip_port, local_media_ip = self.inbound_dialog_addresses(remote_media_ip, transport=transport, conn=conn, nat_mode=nat_mode)
        
        try:
            session = self.make_media_session(session_class, remote_media_ip, remote_media_port, generator, call_id, early_media_status)
        except SipCongestionError as exc:
            return self.build_503(headers, local_ip=local_sip_ip, local_port=local_sip_port, transport=transport, reason_text=str(exc))
        self.set_session_rtp_latching(session, rtp_latching_enabled)
        self.set_session_codec(session, negotiated_codec, negotiated_payload_type)
        local_media_ip, local_media_port = self.inbound_media_address_for_source(
            self.session_media_socket(session),
            remote_media_ip,
            local_media_ip,
            local_sip_ip,
            transport=transport,
            nat_mode=nat_mode,
        )

        try:
            self.run_trigger_preflight(session)
        except Exception:
            traceback.print_exc()
            return self.build_503(headers, local_ip=local_sip_ip, local_port=local_sip_port, transport=transport)
        
        asset_video = getattr(session, "video_asset", None)
        incoming_video = None
        video_answer = None
        if isinstance(session, EchoRTPSession):
            session.signaling_ip = source_ip
            session.set_audio_offer(body)
            video_answer = self.echo_video_answer(
                session, body, source_ip, origin, nat_mode, local_sip_ip, transport,
            )
        elif trigger_name == "intercom" or asset_video:
            incoming_video = self.inbound_video(body, source_ip, origin, nat_mode)
            session.video_leg = None
            session.incoming_video = incoming_video
            session.video_require_both = bool(incoming_video and self.read_setting("sip_video_require_both") == "1")
            if incoming_video:
                try:
                    session.video_leg = self.inbound_video_leg(incoming_video, local_sip_ip, transport, nat_mode)
                except SipCongestionError:
                    session.incoming_video = None
                if asset_video and session.video_leg:
                    video_answer = session.asset_video_answer(incoming_video, session.video_require_both)

        prime_call = None
        cdr_id = transparent.start_call_detail_record(
            self.connect_db, call_id, "inbound",
            self.caller_identity_from_headers(headers).get("cid"), user,
        )
        with self.lock:
            call = self.calls.get(call_id)
            if call is None:
                from_h = self.get_first(headers, "From")
                to_h = self.get_first(headers, "To")
                local_tag = uuid.uuid4().hex[:10]
                if "tag=" not in to_h.lower():
                    to_h = to_h + ";tag=" + local_tag
                contact = self.normalize_dialog_contact(
                    self.get_first(headers, "Contact"),
                    source_ip,
                    source_port,
                    transport=transport,
                    nat_mode=nat_mode,
                )
                
                call = {
                    "session": session,
                    "started": False,
                    "headers": headers,
                    "remote_sip_ip": source_ip,
                    "remote_media_ip": remote_media_ip,
                    "remote_media_port": remote_media_port,
                    "remote_sip_port": source_port,
                    "local_ip": local_media_ip,
                    "local_port": local_media_port,
                    "local_sip_ip": local_sip_ip,
                    "local_sip_port": local_sip_port,
                    "from_h": from_h,
                    "to_h": to_h,
                    "local_tag": local_tag,
                    "call_id": call_id,
                    "cseq": self.get_first(headers, "CSeq"),
                    "local_cseq": 2,
                    "contact": contact,
                    "transport": transport,
                    "has_video": has_video,
                    "conn": conn,
                    "on_start": on_start,
                    "on_start_ran": False,
                    "early_media_status": early_media_status,
                    "rtp_latching_enabled": rtp_latching_enabled,
                    "record_routes": self.get_all(headers, "Record-Route"),
                    "trigger": trigger,
                    "disa_supervision_frequency": disa_frequency,
                    "user": user,
                    "client_trunk_id": client_trunk_id, "dialplan_origin": origin, "trigger_groups": trigger_groups, "speaker_name": speaker_name, "speaker_caller": speaker_caller,
                    "nat_mode": nat_mode,
                    "codec": negotiated_codec,
                    "codec_payload_type": negotiated_payload_type,
                    "cucm_narrowband": cucm_narrowband,
                    "cdr_id": cdr_id,
                    "cdr_answered": False,
                }
                self.calls[call_id] = call

            if trigger_name == "intercom" and not early_media_status:
                call["ringing"] = True
            elif early_media_status:
                self.activate_call_media(call, run_on_start=True)
            else:
                prime_call = call

        if prime_call is not None:
            self.prime_inbound_media_path(prime_call)

        sdp = self.build_invite_sdp(
            call["local_ip"],
            call["local_port"],
            disable_video=call["has_video"],
            offer_body=body,
            video_media=video_answer,
            telephone_event_payload=getattr(session, "telephone_event_payload", 101),
            codec_names=[call.get("codec")],
            payload_type_overrides={call.get("codec"): call.get("codec_payload_type")},
        )
        if call.get("ringing"):
            call["answer_sdp"] = sdp
            if trigger_arg.startswith(("direct:", "outbound:")) and self.direct_caller(origin, body, source_ip, remote_media_ip):
                codecs = codec_preferences or self.sip_codec_preferences()
                common = {codec: intercom_payloads[codec] for codec in codecs if codec in intercom_payloads}
                if common:
                    session.direct_offer = (remote_media_ip, remote_media_port, common)
                else:
                    sip_debug(f"direct RTP skipped call={call_id} reason=no supported audio payload")

            def signal(status, peer=None):
                if status == "200 OK":
                    path = f"direct {remote_media_ip}:{remote_media_port} to {peer.remote_media_ip}:{peer.remote_media_port}" if peer else "OPS relay"
                    sip_debug(f"intercom RTP call={call_id} path={path}")
                with session.lock:
                    peers = [peer] if peer else list(session.participants or session.early)
                media = [item.video_leg.remote for item in peers if item.video_leg]
                direct_video = peer.video_leg.remote if peer and peer.video_leg else None
                answer_video = self.call_video_answer(
                    incoming_video, session.video_leg, media, session.video_require_both, direct_video,
                )
                ip, port = (peer.remote_media_ip, peer.remote_media_port) if peer else (call["local_ip"], call["local_port"])
                audio_codec = peer.negotiated_codec if peer else call["codec"]
                audio_payload = peer.negotiated_payload_type if peer else call["codec_payload_type"]
                call["answer_sdp"] = self.build_invite_sdp(
                    ip, port, disable_video=has_video, codec_names=[audio_codec],
                    payload_type_overrides={audio_codec: audio_payload}, video_media=answer_video, offer_body=body,
                )
                self.intercom_progress(call, status)

            session.signal = signal
            call["invite_response"] = self.intercom_response(call, "180 Ringing")
            return call["invite_response"]
        status = "183 Session Progress" if call["early_media_status"] else "200 OK"
        if status == "200 OK":
            call["cdr_answered"] = True
            transparent.update_call_detail_record(
                self.connect_db, call.get("cdr_id"), status="answered", answered=True,
            )
        return self.build_response(
            headers,
            status,
            body=sdp,
            local_ip=call.get("local_sip_ip") or call["local_ip"],
            local_port=call.get("local_sip_port"),
            transport=transport,
            call_tag=call["local_tag"],
            extra_headers=["Supported: from-change"] if trigger_name == "disa" else self.speaker_identity_headers(call),
        )

    def intercom_response(self, call, status):
        return self.build_response(
            call["headers"], status, body=call["answer_sdp"] if status.startswith(("183", "200")) else "",
            local_ip=call.get("local_sip_ip") or call["local_ip"], local_port=call.get("local_sip_port"),
            transport=call["transport"], call_tag=call["local_tag"],
            extra_headers=self.speaker_identity_headers(call) if status.startswith(("180", "183", "200")) else None,
        )

    def intercom_progress(self, call, status):
        answered = status == "200 OK"
        with self.lock:
            if self.calls.get(call["call_id"]) is not call or not call.get("ringing"):
                return
            if call["invite_response"].startswith("SIP/2.0 " + status):
                return
            call["ringing"] = status != "200 OK"
            call["invite_response"] = self.intercom_response(call, status)
            if answered:
                call["cdr_answered"] = True
            self.send_packet_to_call(call, call["invite_response"])
        if answered:
            transparent.update_call_detail_record(
                self.connect_db, call.get("cdr_id"), status="answered", answered=True,
            )

    def transparent_route(self, uri, headers, source_ip, client_trunk_id, source_port=None, transport="udp", conn=None):
        if client_trunk_id is None and self.is_speaker_request(headers, "From"):
            return None
        target = transparent.dial_string(self.request_user_from_uri(uri))
        to_target = transparent.dial_string(self.request_user_from_uri(self.get_first(headers, "To")))
        if not (target or to_target):
            return None
        source = transparent.dial_string(self.request_user_from_uri(self.sip_uri_from_header(self.get_first(headers, "From"))))
        connection = self.connect_db()
        try:
            with connection.cursor(pymysql.cursors.DictCursor) as cursor:
                try:
                    cursor.execute(
                        f"SELECT p.*, t.auth, t.username, t.ipaddr FROM `{transparent.PROFILE_TABLE}` p "
                        "JOIN `sip-trunks` t ON t.id=p.inbound_trunk WHERE t.speaker_delay IS NULL ORDER BY p.id"
                    )
                except pymysql.err.ProgrammingError as exc:
                    if exc.args[0] == 1146:
                        return None
                    raise
                profiles = cursor.fetchall()
                if not profiles:
                    return None
                username = self.extract_username_from_auth(headers)
                with self.outbound_lock:
                    peers = [
                        str(key) for key, state in self.outbound_trunks.items()
                        if source_ip in (state.get("trusted_ips") or set())
                    ]
                bound_trunk = str(client_trunk_id) if client_trunk_id is not None else (peers[0] if len(peers) == 1 else None)
                with self.lock:
                    registered_users = {
                        name for name, (route, state) in self.registration_peers.items()
                        if self.registrations.get(name, 0) > time.time()
                        and route["host"] == source_ip and route["port"] == source_port
                        and route["transport"] == transport and (transport == "udp" or state["conn"] is conn)
                    }
                if client_trunk_id is None and registered_users:
                    cursor.execute("SELECT id FROM `sip-trunks` WHERE speaker_delay IS NOT NULL AND username IN %s LIMIT 1",
                                   (tuple(registered_users),))
                    if cursor.fetchone():
                        return None
                for profile in profiles:
                    trunk_id = str(profile["inbound_trunk"])
                    if client_trunk_id is not None:
                        authorized = trunk_id == bound_trunk
                    elif str(profile["auth"]).upper() == "IP":
                        trunk_ip = profile["ipaddr"]
                        authorized = trunk_ip not in {"0.0.0.0", "0.0.0.0/0", "::/0"} and auth.ip_match(source_ip, trunk_ip)
                    elif username and username == profile["username"]:
                        authorized = self.ip_allowed("INVITE", source_ip, headers=headers, allow_ip=False)
                    else:
                        authorized = trunk_id == bound_trunk or (
                            str(profile["auth"]).upper() == "USERPASS"
                            and len(registered_users) == 1 and profile["username"] in registered_users
                        )
                    if not authorized:
                        continue
                    rules = transparent.decode_rules(profile["rules"])
                    destinations = (to_target, target) if self.request_user_from_uri(uri) == profile["username"] else (target, to_target)
                    for destination in dict.fromkeys(destinations):
                        if not destination:
                            continue
                        rule = transparent.match_rule(rules, source, destination)
                        if rule and str(rule.get("outbound_trunk")) != trunk_id:
                            recording = feature_override("FEATURE_CALLRECORDING")
                            if recording is None:
                                recording = feature_enabled({CALL_RECORDING: query_setting(cursor, CALL_RECORDING, "0")}, CALL_RECORDING, "FEATURE_CALLRECORDING")
                            record = bool(rule.get("record_calls", profile["record_calls"])) and recording
                            tone = record and query_setting(cursor, "play_recording_tone", "1") == "1"
                            return profile, rule, source, destination, record, tone
        finally:
            connection.close()
        return None

    def start_transparent_call(self, call_id, headers, body, addr, transport, conn, send, route):
        profile, rule, source, target, record, tone = route
        source_ip, source_port = addr[:2]
        via = self.get_first(headers, "Via")
        cseq = self.get_first(headers, "CSeq").split()[:1]
        identity = (source_ip, source_port, via, cseq)
        cancel = threading.Event()
        with self.lock:
            if call_id in self.pending_transparent_calls:
                return
            if len(self.pending_transparent_calls) >= 64:
                send(self.build_response(headers, "503 Service Unavailable"))
                return
            self.pending_transparent_calls[call_id] = (identity, cancel)
        destination = transparent.dial_string(rule.get("translation") or target)
        caller_number = self.transparent_caller_identity(headers)["number"]
        cdr_id = transparent.start_call_detail_record(
            self.connect_db, call_id, "inbound", caller_number, destination,
        )

        def worker():
            outbound = None
            inbound_socket = None
            inbound_video_leg = None
            recording = None
            installed = False
            local_tag = uuid.uuid4().hex[:10]
            signal_ip, signal_port = None, None
            early_stop = threading.Event()
            early_thread = None
            early_legs = []
            early_sdp = None
            early_codec = None
            early_payload_type = None
            early_direct = False
            early_video = None

            def stop_early_relay():
                if early_thread is not None:
                    early_stop.set()
                    early_thread.join()

            def respond(status, sdp=""):
                send(self.build_response(headers, status, body=sdp, local_ip=signal_ip, local_port=signal_port,
                                         transport=transport, call_tag=local_tag))

            try:
                nat_mode = self.sip_nat_mode()
                signal_ip, signal_port = self.inbound_response_address(source_ip, transport=transport, conn=conn, nat_mode=nat_mode)
                max_forwards = min(70, safe_int(self.get_first(headers, "Max-Forwards"), 70))
                if max_forwards <= 0:
                    respond("483 Too Many Hops")
                    return
                inbound_payloads = {}
                preferred = self.sip_codec_preferences()
                media_ip, media_port, has_video, codec, payload_type = self.parse_sdp_offer(
                    body, source_ip, nat_mode=nat_mode, codec_preferences=preferred, codec_payloads=inbound_payloads,
                )
                if not media_port or not inbound_payloads:
                    respond("488 Not Acceptable Here")
                    return
                common_candidates = [candidate for candidate in preferred if candidate in inbound_payloads]
                outbound_preferences = common_candidates + [candidate for candidate in preferred if candidate not in inbound_payloads]
                inbound_socket = self.bind_rtp_socket()
                if not destination:
                    respond("484 Address Incomplete")
                    return
                caller_identity = self.transparent_caller_identity(headers)
                caller_number = caller_identity["number"]
                override_number = transparent.dial_string(rule.get("caller_id_override"))
                if override_number and not caller_identity["private"]:
                    caller_identity = dict(caller_identity, number=override_number)
                if rule.get("custom_message") and rule.get("recipients") and not cancel.is_set():
                    with self.lock:
                        now = time.monotonic()
                        self.transparent_broadcast_attempts = {
                            attempt: expiry for attempt, expiry in self.transparent_broadcast_attempts.items() if expiry > now
                        }
                        attempt = (call_id, source_ip, tuple(cseq))
                        send_broadcast = attempt not in self.transparent_broadcast_attempts
                        if send_broadcast:
                            self.transparent_broadcast_attempts[attempt] = now + 120
                    if send_broadcast:
                        threading.Thread(
                            target=transparent.send_custom_rule_broadcast,
                            args=(self.connect_db, rule["custom_message"], rule["recipients"], profile["name"], caller_number, target, destination),
                            daemon=True,
                        ).start()
                incoming_video = self.inbound_video(body, source_ip, profile["inbound_trunk"], nat_mode)
                require_both = bool(incoming_video and self.read_setting("sip_video_require_both") == "1")
                if incoming_video:
                    try:
                        inbound_video_leg = self.inbound_video_leg(incoming_video, signal_ip, transport, nat_mode)
                    except SipCongestionError:
                        incoming_video = None
                direct_offer = None
                if (
                    profile["direct_media"] and common_candidates and not record
                    and self.effective_nat_mode(nat_mode) != "yes"
                    and self.direct_caller(profile["inbound_trunk"], body, source_ip, media_ip)
                ):
                    direct_offer = (media_ip, media_port, {candidate: inbound_payloads[candidate] for candidate in common_candidates})

                def on_progress(call, response, media_ready):
                    nonlocal early_thread, early_sdp, early_codec, early_payload_type, early_direct, early_video
                    status_code = safe_int(response.get("status_code"), 0)
                    if cancel.is_set() or status_code not in {180, 183}:
                        return
                    status = "180 Ringing" if status_code == 180 else "183 Session Progress"
                    if early_sdp is not None:
                        respond(status, early_sdp if response.get("body") else "")
                        return
                    if not media_ready or not response.get("body"):
                        respond(status)
                        return

                    early_codec = call.negotiated_codec if call.negotiated_codec in inbound_payloads else codec
                    early_payload_type = inbound_payloads[early_codec]
                    early_direct = bool(getattr(call, "direct_offer", None))
                    if early_direct:
                        if (
                            not self.direct_answer_matches(call)
                            or early_codec != call.negotiated_codec or early_payload_type != call.negotiated_payload_type
                        ):
                            respond(status)
                            return
                        early_ip, early_port = call.remote_media_ip, call.remote_media_port
                    else:
                        early_ip, early_port = self.inbound_media_address_for_source(
                            inbound_socket, media_ip, self.local_ip_for(media_ip), signal_ip, transport=transport, nat_mode=nat_mode,
                        )
                        early_legs.extend((
                            transparent.MediaLeg(inbound_socket, media_ip, media_port, early_codec, early_payload_type, source_ip),
                            transparent.MediaLeg(call.rtp_socket, call.remote_media_ip, call.remote_media_port,
                                                 call.negotiated_codec, call.negotiated_payload_type, call.remote_sip_ip),
                        ))
                    remote_video = call.video_leg.remote if call.video_leg else None
                    early_video = self.call_video_answer(
                        incoming_video, inbound_video_leg, [remote_video], require_both, remote_video if early_direct else None,
                    )
                    early_sdp = self.build_invite_sdp(
                        early_ip, early_port, disable_video=has_video, codec_names=[early_codec], video_media=early_video, offer_body=body,
                        payload_type_overrides={early_codec: early_payload_type},
                    )
                    respond(status, early_sdp)
                    if early_legs:
                        call.media_path_primed = True
                        early_thread = threading.Thread(target=transparent.relay_early_media, args=(*early_legs, early_stop), daemon=True)
                        early_thread.start()
                        if early_video:
                            video.start_relay(early_stop, lambda: [inbound_video_leg, call.video_leg])

                def dial(media_offer):
                    return self.place_outbound_call(
                        rule["outbound_trunk"], destination, caller_identity=caller_identity,
                        direct_offer=media_offer, cancel_event=cancel, max_forwards=max_forwards - 1,
                        codec_preferences=outbound_preferences, on_progress=on_progress, transparent_call=True,
                        incoming_video=incoming_video, video_require_both=require_both,
                    )

                outbound = dial(direct_offer)
                stop_early_relay()
                direct = bool(getattr(outbound, "direct_offer", None))
                if direct and early_sdp is None and not outbound.answered and outbound.invite_status in {415, 488, 606} and not cancel.is_set():
                    outbound = dial(None)
                    stop_early_relay()
                    direct = False
                if direct and outbound.answered and (
                    not self.direct_answer_matches(outbound)
                    or inbound_payloads.get(outbound.negotiated_codec) != outbound.negotiated_payload_type
                ):
                    if not self.reanchor_transparent_call(outbound, cancel):
                        respond("487 Request Terminated" if cancel.is_set() else "488 Not Acceptable Here")
                        return
                    direct = False
                if cancel.is_set():
                    respond("487 Request Terminated")
                    return
                if not outbound.answered:
                    status = getattr(outbound, "invite_status", 0)
                    print_developer_log(
                        f"Transparent SIP outbound trunk {rule['outbound_trunk']} rejected call {call_id}: "
                        f"{status or 'no response'} {outbound.failure_reason}"
                    )
                    if status in {404, 480, 486, 488, 503, 603}:
                        respond(f"{status} {self.response_reason_text(status)}")
                    elif status in {401, 407}:
                        respond("502 Outbound trunk authentication failed")
                    elif outbound.failure_reason == "Answer timed out":
                        respond("504 Outbound trunk did not answer")
                    else:
                        respond("502 Outbound trunk call failed")
                    return
                if early_sdp:
                    codec, payload_type = early_codec, early_payload_type
                elif outbound.negotiated_codec in inbound_payloads:
                    codec = outbound.negotiated_codec
                    payload_type = inbound_payloads[codec]
                if record:
                    try:
                        recording = transparent.CallRecorder(self.connect_db, caller_number, destination, cdr_id)
                    except OSError as exc:
                        print_developer_log(f"Unable to open transparent SIP call recording: {exc}")
                legs = []
                anchor = self.inbound_media_address_for_source(
                    inbound_socket, media_ip, self.local_ip_for(media_ip), signal_ip, transport=transport, nat_mode=nat_mode,
                )
                if direct:
                    local_media_ip, local_media_port = outbound.remote_media_ip, outbound.remote_media_port
                else:
                    local_media_ip, local_media_port = anchor
                    legs = [
                        transparent.MediaLeg(inbound_socket, media_ip, media_port, codec, payload_type, source_ip),
                        transparent.MediaLeg(outbound.rtp_socket, outbound.remote_media_ip, outbound.remote_media_port,
                                             outbound.negotiated_codec, outbound.negotiated_payload_type, outbound.remote_sip_ip),
                    ]
                    if early_legs:
                        legs[0] = early_legs.pop(0)
                        early_outbound = early_legs[0]
                        if (
                            early_outbound.socket is outbound.rtp_socket
                            and early_outbound.codec == outbound.negotiated_codec
                            and early_outbound.payload_type == outbound.negotiated_payload_type
                            and early_outbound.signaled_peer == (outbound.remote_media_ip, outbound.remote_media_port)
                        ):
                            legs[1] = early_legs.pop()
                session = transparent.TransparentSession(self, call_id, outbound, inbound_socket, legs, recording, tone)
                session.media_parameters = [
                    (media_ip, media_port, codec, payload_type),
                    (outbound.remote_media_ip, outbound.remote_media_port, outbound.negotiated_codec, outbound.negotiated_payload_type),
                ]
                session.remote_sequences = [safe_int(cseq[0], 0) if cseq else 0, 0]
                session.video_leg = inbound_video_leg
                remote_video = outbound.video_leg.remote if outbound.video_leg else None
                answer_video = self.call_video_answer(
                    incoming_video, inbound_video_leg, [remote_video], require_both, remote_video if direct else None,
                )
                sdp = early_sdp if early_sdp and early_direct == direct and early_video == answer_video else self.build_invite_sdp(
                    local_media_ip, local_media_port, disable_video=has_video, codec_names=[codec], video_media=answer_video, offer_body=body,
                    payload_type_overrides={codec: payload_type},
                )
                answer = self.build_response(headers, "200 OK", body=sdp, local_ip=signal_ip, local_port=signal_port,
                                             transport=transport, call_tag=local_tag)
                with self.lock:
                    if not cancel.is_set():
                        self.calls[call_id] = {
                            "session": session, "call_id": call_id, "transparent_answer": answer,
                            "transparent_identity": identity, "remote_sip_ip": source_ip, "remote_sip_port": source_port,
                            "transport": transport, "conn": conn, "local_ip": local_media_ip,
                            "local_sip_ip": signal_ip, "local_sip_port": signal_port, "local_tag": local_tag,
                            "from_h": self.get_first(headers, "From"), "to_h": f'{self.get_first(headers, "To")};tag={local_tag}',
                            "contact": self.normalize_dialog_contact(self.get_first(headers, "Contact"), source_ip,
                                                                       source_port, transport=transport, nat_mode=nat_mode),
                            "record_routes": self.get_all(headers, "Record-Route"),
                            "codec": codec, "codec_payload_type": payload_type,
                            "nat_mode": nat_mode, "anchor": anchor, "local_cseq": 2,
                            "cdr_id": cdr_id, "cdr_answered": True,
                        }
                        outbound.transparent_session = session
                        installed = True
                if not installed:
                    respond("487 Request Terminated")
                    return
                def expire_unacknowledged():
                    with self.lock:
                        call = self.calls.get(call_id)
                        if not call or call["session"] is not session or call.get("started"):
                            return
                        self.calls.pop(call_id)
                    transparent.update_call_detail_record(
                        self.connect_db, call.get("cdr_id"),
                        status="missed", ended=True, detail="Call was not acknowledged",
                    )
                    session.stop()

                session.answer_timer = threading.Timer(32, expire_unacknowledged)
                session.answer_timer.daemon = True
                session.answer_timer.start()
                transparent.update_call_detail_record(
                    self.connect_db, cdr_id, status="answered", answered=True,
                )
                send(answer)
                if not rule.get("custom_message") and rule.get("message") and rule.get("recipients"):
                    from sip.triggers.message import handle
                    groups = ".".join(str(group) for group in rule["recipients"])
                    handle(f"{groups}:{rule['message']}", sender=caller_number or transparent.UNKNOWN_CALL_SENDER)
            except SipOutboundRouteError as exc:
                print_developer_log(f"Transparent SIP outbound trunk {rule['outbound_trunk']} has no route: {exc}")
                respond("502 Outbound trunk unavailable")
            except Exception as exc:
                print_developer_log(f"Transparent SIP call setup failed: {exc}")
                if installed:
                    self.stop_call(call_id)
                else:
                    respond("487 Request Terminated" if cancel.is_set() else "503 Service Unavailable")
            finally:
                stop_early_relay()
                for leg in early_legs:
                    leg.close()
                with self.lock:
                    self.pending_transparent_calls.pop(call_id, None)
                if not installed:
                    transparent.update_call_detail_record(
                        self.connect_db, cdr_id, status="failed", ended=True,
                        detail="Transparent call setup did not complete",
                    )
                    if inbound_video_leg:
                        inbound_video_leg.close()
                    if inbound_socket is not None:
                        inbound_socket.close()
                    if outbound is not None:
                        self.finish_outbound_call(outbound.call_id)
                    if recording is not None:
                        recording.close()

        threading.Thread(target=worker, daemon=True).start()

    def handle_packet(self, data, addr, sock, tcp, conn=None, client_trunk_id=None, transport=None):
        if not data.strip():
            return None
        transport = str(transport or ("tcp" if tcp else "udp")).strip().lower()
        method, uri, version, headers, body = self.parse_request(data)
        
        if not method:
            return None

        if method != "SIP/2.0" and self.should_drop_silently(headers, addr[0], conn=conn):
            return None

        if method != "SIP/2.0":
            headers = self.nat_annotate_request_headers(headers, addr[0], addr[1], transport)
            
        if method == "SIP/2.0":
            status_code = uri
            call_id = self.get_first(headers, "Call-ID")
            cseq = self.get_first(headers, "CSeq")
            lower_headers = {str(name).lower(): value for name, value in headers if name}
            response = {
                "status_code": safe_int(status_code, 0),
                "status_text": str(uri or ""),
                "headers": lower_headers,
                "body": body,
                "to": self.get_first(headers, "To"),
                "record_routes": self.get_all(headers, "Record-Route"),
                "source_ip": addr[0],
                "source_port": addr[1],
            }
            outbound_call = None
            is_invite_response = call_id and "INVITE" in str(cseq or "").upper()
            if is_invite_response:
                with self.outbound_lock:
                    outbound_call = self.outbound_calls.get(str(call_id))
            if call_id and cseq and self.queue_client_response(call_id, cseq, response):
                return None
            if outbound_call is not None:
                if getattr(outbound_call, "transparent", False):
                    if safe_int(str(cseq).split()[0], 0) == outbound_call.cseq and 200 <= safe_int(status_code, 0) < 300:
                        outbound_call.acked_invite_cseqs.discard(outbound_call.cseq)
                        self.send_outbound_ack(outbound_call, response=response)
                    return None
                with self.outbound_lock:
                    state = self.outbound_trunks.get(str(outbound_call.trunk_id))
                try:
                    self.handle_outbound_invite_progress(outbound_call, response, state=state)
                except Exception:
                    traceback.print_exc()
                if safe_int(status_code, 0) >= 200:
                    try:
                        self.send_outbound_ack(outbound_call, response=response)
                    except Exception:
                        pass
                return None
            if call_id:
                with self.lock:
                    ping_info = self.pending_pings.pop(call_id, None)
                if ping_info:
                    if status_code == "200":
                        user_agent = self.get_first(headers, "User-Agent") or self.get_first(headers, "Server") or "Unknown"
                        auth.update_trunk_status_by_ip(ping_info['ip'], f"Online, '{user_agent}'")
                    else:
                        auth.update_trunk_status_by_ip(ping_info['ip'], "Offline")
            return None
            
        if method == "OPTIONS":
            self.mark_authorized_trunk_seen("OPTIONS", addr[0], headers, transport=transport)
            response = self.build_response(headers, "200 OK")
        elif method == "SUBSCRIBE":
            response = self.line_keys.subscribe(self, headers, addr, transport, conn)
        elif method == "NOTIFY":
            response = self.night_ringers.notify(self, headers, body, addr)
        elif method == "REGISTER":
            username = self.extract_username_from_auth(headers)
            speaker = self.is_speaker_request(headers, "To")
            if self.ip_allowed("REGISTER", addr[0], headers=headers, allow_ip=not speaker):
                contact = self.get_first(headers, "Contact")
                expires = self.get_first(headers, "Expires")
                contact_expiry = re.search(r";\s*expires\s*=\s*(\d+)", contact or "", re.IGNORECASE)
                if contact_expiry:
                    expires = contact_expiry.group(1)
                try:
                    expires_int = int(expires) if expires else 3600
                except:
                    expires_int = 3600
                
                extra = []
                if contact:
                    extra.append(f"Contact: {contact}")
                extra.append(f"Expires: {expires_int}")
                
                response = self.build_response(headers, "200 OK", extra_headers=extra, is_register=True)
                
                if username and (speaker or self.ip_allowed("REGISTER", addr[0], headers=headers, allow_ip=False)):
                    user_agent = self.get_first(headers, "User-Agent") or "Unknown"
                    if expires_int > 0:
                        registered_route = {"host": addr[0], "port": addr[1], "transport": transport}
                        with self.lock:
                            cleared_attempts = self.sip_intrusion_attempts.pop(addr[0], None)
                            self.registrations[username] = time.time() + expires_int
                            self.registration_peers[username] = (
                                registered_route,
                                {"conn": conn, "send_lock": threading.Lock(), "active_route": registered_route},
                            )
                        if cleared_attempts:
                            self.save_sip_intrusion_storage()
                        auth.update_trunk_status_by_user(username, f"{addr[0]}, '{user_agent}'")
                        _auth_update_trunk_connection_by_user(username, addr[0], transport, expires_int)
                    else:
                        with self.lock:
                            self.registrations.pop(username, None)
                            self.registration_peers.pop(username, None)
                        auth.update_trunk_status_by_user(username, "Offline")
                        _auth_update_trunk_connection_by_user(username, "", "")
            else:
                if self.note_unauthorized_attempt(addr[0], "REGISTER", conn=conn):
                    response = None
                else:
                    nonce = uuid.uuid4().hex
                    response = self.build_response(headers, "401 Unauthorized", extra_headers=[f'WWW-Authenticate: Digest realm="OpenPagingServer", nonce="{nonce}", algorithm=MD5, qop="auth"'])
        elif method == "INVITE":
            night_ringer_response = self.night_ringers.extension_response(self, headers, addr, transport)
            if night_ringer_response is not None:
                encoded = night_ringer_response.encode("utf-8")
                if tcp:
                    return encoded
                sock.sendto(encoded, addr)
                return None
            call_id = self.get_first(headers, "Call-ID")

            def send_invite_response(message):
                payload = message.encode("utf-8")
                if tcp:
                    conn.sendall(payload)
                else:
                    sock.sendto(payload, addr)

            def dispatch_reinvite(session, side):
                threading.Thread(
                    target=self.transparent_reinvite,
                    args=(session, side, headers, body, addr, transport, conn, send_invite_response), daemon=True,
                ).start()

            with self.outbound_lock:
                outbound_call = self.outbound_calls.get(str(call_id))
            if outbound_call is not None:
                if getattr(outbound_call, "transparent", False):
                    session = getattr(outbound_call, "transparent_session", None)
                    if session is not None:
                        dispatch_reinvite(session, 1)
                        return None
                    response = self.build_response(headers, "491 Request Pending", call_tag=outbound_call.local_tag)
                    if tcp:
                        return response.encode("utf-8")
                    sock.sendto(response.encode("utf-8"), addr)
                    return None
                intercom = getattr(outbound_call, "intercom_session", None)
                direction = "sendrecv"
                version = 1
                if intercom and getattr(outbound_call, "hold_capable", False) and body:
                    if addr[0] != outbound_call.remote_sip_ip:
                        send_invite_response(self.build_response(headers, "403 Forbidden"))
                        return None
                    intercom.sdp_versions[1] += 1
                    version = intercom.sdp_versions[1]
                    holding = self.sdp_offer_is_hold(body)
                    intercom.change_hold(outbound_call, holding)
                    if holding:
                        direction = "recvonly" if self.transparent_sdp_direction(body) == "sendonly" else "inactive"
                if getattr(outbound_call, "direct_offer", None):
                    remote = (outbound_call.remote_media_ip, outbound_call.remote_media_port, outbound_call.direct_offer[2])
                    send_invite_response(self.direct_refresh(
                        headers, body, addr[0], transport, outbound_call.local_sip_ip, outbound_call.local_sip_port,
                        outbound_call.local_tag, remote, outbound_call.direct_offer,
                        video_leg=outbound_call.video_leg, video_peer=intercom.video_leg if intercom else None,
                        require_both=outbound_call.video_require_both,
                    ))
                    return None
                video_source_matches = addr[0] == outbound_call.remote_sip_ip
                outbound_call.remote_sip_ip = str(addr[0] or outbound_call.remote_sip_ip or "")
                outbound_call.remote_sip_port = safe_int(addr[1], outbound_call.remote_sip_port or 5060)
                outbound_call.transport = transport or outbound_call.transport
                outbound_call.conn = conn
                contact = self.get_first(headers, "Contact")
                if contact:
                    outbound_call.remote_contact = contact
                record_routes = self.get_all(headers, "Record-Route")
                if record_routes:
                    outbound_call.record_routes = record_routes
                if body:
                    remote_media_ip, remote_media_port, _, negotiated_codec, negotiated_payload_type = self.parse_sdp_offer(body, outbound_call.remote_sip_ip)
                    if remote_media_port:
                        outbound_call.remote_media_ip = remote_media_ip
                        outbound_call.remote_media_port = remote_media_port
                        outbound_call.negotiated_codec = negotiated_codec
                        outbound_call.negotiated_payload_type = negotiated_payload_type
                        outbound_call.set_telephone_event_payload(body)
                        outbound_call.rtp_latching_enabled = True
                        sip_debug(
                            f"outbound rtp target call={getattr(outbound_call, 'call_id', '')} "
                            f"remote={remote_media_ip}:{remote_media_port} local={sip_sockname(outbound_call.rtp_socket)}"
                        )
                answer_video = None
                leg = outbound_call.video_leg
                if body and leg and intercom and video_source_matches:
                    remote_video = intercom.video_leg.remote if intercom.video_leg else None
                    offered = video.read_media(self, body, addr[0], [item.codec for item in outbound_call.incoming_video.formats],
                                               outbound_call.video_nat_mode)
                    if offered:
                        answer_video = self.call_video_answer(offered, leg, [remote_video], outbound_call.video_require_both)
                    else:
                        leg.set_remote(None)
                sdp = self.build_invite_sdp(
                    outbound_call.advertised_media_ip,
                    outbound_call.advertised_media_port,
                    direction=direction,
                    sdp_version=version,
                    disable_video="m=video " in body,
                    offer_body=body,
                    video_media=answer_video,
                    codec_names=[outbound_call.negotiated_codec],
                    payload_type_overrides={outbound_call.negotiated_codec: outbound_call.negotiated_payload_type},
                )
                response = self.build_response(
                    headers,
                    "200 OK",
                    body=sdp,
                    local_ip=outbound_call.local_sip_ip,
                    local_port=outbound_call.local_sip_port,
                    transport=transport,
                    call_tag=outbound_call.local_tag,
                )
                encoded = response.encode("utf-8")
                if tcp:
                    return encoded
                sock.sendto(encoded, addr)
                return None
            trusted = client_trunk_id is not None or self.outbound_source_is_trusted(addr[0])
            trying = self.build_response(headers, "100 Trying")
            try:
                encoded_trying = trying.encode("utf-8")
                if tcp:
                    if conn is not None:
                        conn.sendall(encoded_trying)
                else:
                    sock.sendto(encoded_trying, addr)
            except Exception:
                pass
            with self.lock:
                existing = self.calls.get(call_id)
                pending = self.pending_transparent_calls.get(call_id)
            if (existing and existing.get("invite_response") and existing["remote_sip_ip"] == addr[0]
                    and existing["cseq"] == self.get_first(headers, "CSeq")):
                response = existing["invite_response"]
            elif existing and existing.get("transparent_answer"):
                identity = (addr[0], addr[1], self.get_first(headers, "Via"), self.get_first(headers, "CSeq").split()[:1])
                if identity == existing["transparent_identity"]:
                    response = existing["transparent_answer"]
                else:
                    dispatch_reinvite(existing["session"], 0)
                    return None
            elif pending:
                return None
            else:
                try:
                    route = self.transparent_route(
                        uri, headers, addr[0], client_trunk_id, source_port=addr[1], transport=transport, conn=conn,
                    ) if call_id and not existing else None
                except pymysql.MySQLError as exc:
                    print_developer_log(f"Unable to look up transparent SIP route: {exc}")
                    response = self.build_response(headers, "503 SIP routing database unavailable")
                    if tcp:
                        return response.encode("utf-8")
                    sock.sendto(response.encode("utf-8"), addr)
                    return None
                if route:
                    self.start_transparent_call(call_id, headers, body, addr, transport, conn, send_invite_response, route)
                    return None
                response = self.handle_invite(method, uri, headers, body, addr[0], addr[1], transport=transport, conn=conn,
                                              trusted=trusted, client_trunk_id=client_trunk_id)
                if response and response.startswith("SIP/2.0 180 Ringing"):
                    with self.lock:
                        call = self.calls.get(call_id)
                        if call and call.get("ringing"):
                            send_invite_response(response)
                            self.activate_call_media(call)
                            return None
        elif method == "CANCEL":
            if self.night_ringers.cancel_extension(self, headers, addr, transport):
                return None
            call_id = self.get_first(headers, "Call-ID")
            identity = (addr[0], addr[1], self.get_first(headers, "Via"), self.get_first(headers, "CSeq").split()[:1])
            with self.lock:
                pending = self.pending_transparent_calls.get(call_id)
                call = self.calls.get(call_id)
                if (call and call.get("ringing") and addr[0] == call["remote_sip_ip"]
                        and self.get_first(headers, "CSeq").split()[:1] == call["cseq"].split()[:1]):
                    self.calls.pop(call_id)
                    self.send_packet_to_call(call, self.build_response(headers, "200 OK", call_tag=call["local_tag"]))
                    self.send_packet_to_call(call, self.intercom_response(call, "487 Request Terminated"))
                    self.stop_inbound_call_media(call)
                    return None
                if pending and pending[0] == identity and call_id not in self.calls:
                    pending[1].set()
                    response = self.build_response(headers, "200 OK")
                else:
                    response = self.build_response(headers, "481 Call/Transaction Does Not Exist")
        elif method == "ACK":
            call_id = self.get_first(headers, "Call-ID")
            if call_id:
                with self.outbound_lock:
                    outbound = self.outbound_calls.get(call_id)
                if outbound and getattr(outbound, "transparent_session", None):
                    if addr[0] == outbound.remote_sip_ip and self.get_first(headers, "To").split(";tag=")[-1] == outbound.local_tag:
                        self.transparent_reinvite_ack(outbound.transparent_session, 1, headers, body, addr)
                    return None
                with self.lock:
                    call = self.calls.get(call_id)
                    if call is not None:
                        if call.get("transparent_answer") and (addr[0] != call["remote_sip_ip"] or self.get_first(headers, "To").split(";tag=")[-1] != call["local_tag"]):
                            return None
                        call["remote_sip_ip"] = addr[0]
                        call["remote_sip_port"] = addr[1]
                        call["transport"] = transport
                        call["conn"] = conn
                if call and call.get("transparent_answer"):
                    self.transparent_reinvite_ack(call["session"], 0, headers, body, addr)
                self.start_tone(call_id)
            response = None
        elif method == "BYE":
            call_id = self.get_first(headers, "Call-ID")
            with self.outbound_lock:
                outbound_call = self.outbound_calls.get(str(call_id))
                if outbound_call is not None and getattr(outbound_call, "transparent", False) and addr[0] != outbound_call.remote_sip_ip:
                    return None
                self.outbound_calls.pop(str(call_id), None)
            if outbound_call is not None:
                try:
                    outbound_call.released = True
                    outbound_call.mark_disconnected()
                    transparent.update_call_detail_record(
                        self.connect_db, getattr(outbound_call, "cdr_id", None),
                        status="completed" if outbound_call.answered else "missed", ended=True,
                    )
                finally:
                    try:
                        if getattr(outbound_call, "video_leg", None):
                            outbound_call.video_leg.close()
                        outbound_call.rtp_socket.close()
                    except Exception:
                        pass
                response = self.build_response(headers, "200 OK")
            else:
                local_tag = None
                if call_id:
                    with self.lock:
                        call = self.calls.get(call_id)
                        if call:
                            if call.get("transparent_answer") and addr[0] != call["remote_sip_ip"]:
                                return None
                            if hasattr(call["session"], "on_remote_hangup"):
                                tag = re.search(r";\s*tag=([^;\s]+)", self.get_first(headers, "To"), re.IGNORECASE)
                                if addr[0] != call["remote_sip_ip"] or not tag or tag[1] != call["local_tag"]:
                                    return None
                            local_tag = call.get("local_tag")
                    self.stop_call(call_id, remote_hangup=True)
                response = self.build_response(headers, "200 OK", call_tag=local_tag)
        elif method == "INFO":
            call_id = self.get_first(headers, "Call-ID")
            if call_id:
                with self.lock:
                    outbound = self.outbound_calls.get(call_id)
                    if outbound and outbound.answered and addr[0] == outbound.remote_sip_ip:
                        tag = re.search(r";\s*tag=([^;\s]+)", self.get_first(headers, "To") or "", re.IGNORECASE)
                        cseq = safe_int(self.get_first(headers, "CSeq").partition(" ")[0], -1)
                        if tag and tag[1] == outbound.local_tag and cseq > outbound.replay_info_cseq:
                            outbound.replay_info_cseq = cseq
                            if re.search(r"(?im)^\s*Signal\s*=\s*1\s*$", body):
                                outbound.note_replay_digit()
                    call = self.calls.get(call_id)
                    if call and (self.parse_trigger(call.get("trigger"))[0] == "disa" or
                                 hasattr(call["session"], "on_remote_hangup")):
                        to_header = self.get_first(headers, "To")
                        tag = re.search(r";\s*tag=([^;\s]+)", to_header, re.IGNORECASE)
                        if addr[0] != call["remote_sip_ip"] or not tag or tag[1] != call["local_tag"]:
                            call = None
                    if call and hasattr(call["session"], "_append_digit"):
                        body_lower = body.lower()
                        signal_match = re.search(r'signal\s*=\s*([0-9abcd\*#]+|%23)', body_lower, re.IGNORECASE)
                        if signal_match:
                            sig = signal_match.group(1)
                            if sig == "%23" or (sig == "11" and hasattr(call["session"], "on_remote_hangup")):
                                sig = "#"
                            sig = sig.upper()
                            if sig in ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "#", "A", "B", "C", "D"):
                                cseq = safe_int(self.get_first(headers, "CSeq").partition(" ")[0], 0)
                                if not cseq or cseq > call.get("last_dtmf_info_cseq", 0):
                                    if cseq:
                                        call["last_dtmf_info_cseq"] = cseq
                                    call["session"]._append_digit(sig)
                    elif call and hasattr(call["session"], "dtmf_event_flag"):
                        body_lower = body.lower()
                        if "signal=11" in body_lower or "signal=#" in body_lower or "signal=%23" in body_lower:
                            call["session"].dtmf_event_flag = True
            response = self.build_response(headers, "200 OK")
        else:
            response = self.build_response(headers, "501 Not Implemented")
            
        if response is None:
            return None
            
        encoded = response.encode("utf-8")
        if tcp:
            return encoded

        sock.sendto(encoded, addr)
        return None

    def udp_loop(self, sock):
        while not self.stop_event.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except OSError:
                break
            except:
                continue
            if self.intrusion_ip_blocked(addr[0]):
                continue
            try:
                self.handle_packet(data, addr, sock, False)
            except Exception as e:
                print_developer_log(f"[ERROR] Exception in handle_packet: {e}")
                traceback.print_exc()

    def tcp_message(self, conn):
        buffer_key = id(conn)
        try:
            conn.settimeout(2.0)
        except OSError:
            self.tcp_buffers.pop(buffer_key, None)
            return b""
        data = self.tcp_buffers.get(buffer_key, b"")
        while len(data) < 65535:
            data = data.lstrip(b"\r\n")
            header_end, sep_len = sip_header_end(data)
            if header_end != -1:
                _found, content_length = sip_head_content_length(data[:header_end])
                total_length = header_end + sep_len + max(0, content_length)
                if len(data) >= total_length:
                    message = data[:total_length]
                    remainder = data[total_length:]
                    if remainder:
                        self.tcp_buffers[buffer_key] = remainder
                    else:
                        self.tcp_buffers.pop(buffer_key, None)
                    return message
            try:
                chunk = conn.recv(4096)
                if not chunk:
                    self.tcp_buffers.pop(buffer_key, None)
                    return b""
                data += chunk
                self.tcp_buffers[buffer_key] = data
            except socket.timeout:
                self.tcp_buffers[buffer_key] = data
                if not data:
                    return None
                continue
            except Exception:
                self.tcp_buffers.pop(buffer_key, None)
                return b""
        self.tcp_buffers[buffer_key] = data
        return None

    def tcp_client(self, conn, addr, transport="tcp"):
        if self.intrusion_ip_blocked(addr[0]):
            self.drop_transport_connection(conn)
            return
        try:
            while not self.stop_event.is_set():
                raw = self.tcp_message(conn)
                if raw is None:
                    continue
                if not raw:
                    break
                try:
                    response = self.handle_packet(raw, addr, None, True, conn=conn, transport=transport)
                    if response is not None:
                        conn.sendall(response)
                except Exception as e:
                    print_developer_log(f"[ERROR] Exception in TCP handle_packet: {e}")
                    traceback.print_exc()
        except:
            pass
        finally:
            self.tcp_buffers.pop(id(conn), None)
            with self.lock:
                for username, (_, state) in list(self.registration_peers.items()):
                    if state["conn"] is conn:
                        self.registration_peers.pop(username, None)
                        self.registrations[username] = 0
            try:
                conn.close()
            except:
                pass

    def tcp_loop(self, sock):
        while not self.stop_event.is_set():
            try:
                conn, addr = sock.accept()
            except OSError:
                break
            except:
                continue
            if self.intrusion_ip_blocked(addr[0]):
                self.drop_transport_connection(conn)
                continue
            threading.Thread(target=self.tcp_client, args=(conn, addr), daemon=True).start()

    def tls_client(self, raw_conn, addr, context):
        if self.intrusion_ip_blocked(addr[0]):
            self.drop_transport_connection(raw_conn)
            return
        try:
            conn = context.wrap_socket(raw_conn, server_side=True)
        except (OSError, ssl.SSLError):
            self.drop_transport_connection(raw_conn)
            return
        self.tcp_client(conn, addr, transport="tls")

    def tls_loop(self, sock, context):
        while not self.stop_event.is_set():
            try:
                conn, addr = sock.accept()
            except OSError:
                break
            except Exception:
                continue
            threading.Thread(target=self.tls_client, args=(conn, addr, context), daemon=True).start()

    def close_insecure_sockets(self):
        with self.lock:
            if self.udp_sock is not None:
                try:
                    self.udp_sock.close()
                except Exception:
                    pass
                self.udp_sock = None
            if self.tcp_sock is not None:
                try:
                    self.tcp_sock.close()
                except Exception:
                    pass
                self.tcp_sock = None
            self.active_port = None

    def close_tls_socket(self):
        with self.lock:
            if self.tls_sock is not None:
                try:
                    self.tls_sock.close()
                except Exception:
                    pass
                self.tls_sock = None
            self.active_tls_port = None
            self.tls_configuration = None

    def close_sockets(self):
        self.close_insecure_sockets()
        self.close_tls_socket()

    def try_bind_pair(self, port):
        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            udp_sock.bind(("0.0.0.0", port))
            tcp_sock.bind(("0.0.0.0", port))
            tcp_sock.listen(50)
            return udp_sock, tcp_sock
        except:
            try:
                udp_sock.close()
            except:
                pass
            try:
                tcp_sock.close()
            except:
                pass
            return None, None

    def bind_listeners(self, desired_port):
        candidates = [desired_port]
        if desired_port != 5060:
            candidates.append(5060)
        for port in candidates:
            udp_sock, tcp_sock = self.try_bind_pair(port)
            if udp_sock is not None and tcp_sock is not None:
                with self.lock:
                    self.udp_sock = udp_sock
                    self.tcp_sock = tcp_sock
                    self.active_port = port
                threading.Thread(target=self.udp_loop, args=(udp_sock,), daemon=True).start()
                threading.Thread(target=self.tcp_loop, args=(tcp_sock,), daemon=True).start()
                return True
        return False

    def bind_tls_listener(self, port, certificates, configuration=None):
        context = create_ssl_context(certificates)
        if context is None:
            raise RuntimeError("SIP TLS requires at least one valid installed certificate")
        tls_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            tls_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            tls_sock.bind(("0.0.0.0", port))
            tls_sock.listen(50)
        except Exception:
            tls_sock.close()
            raise
        configuration = configuration or (int(port),)
        with self.lock:
            self.tls_sock = tls_sock
            self.active_tls_port = int(port)
            self.tls_configuration = configuration
        threading.Thread(target=self.tls_loop, args=(tls_sock, context), daemon=True).start()
        return True

    def manager(self):
        from sip.tls_config import valid_names
        last_settings = None
        while not self.stop_event.is_set():
            try:
                self.refresh_intrusion_trunks()
            except Exception:
                traceback.print_exc()
            try:
                enabled, port = self.get_settings()
                if not enabled:
                    if self.enabled is not False or self.udp_sock is not None or self.tcp_sock is not None:
                        self.close_insecure_sockets()
                else:
                    if self.active_port != port or self.udp_sock is None or self.tcp_sock is None:
                        self.close_insecure_sockets()
                        self.bind_listeners(port)
                tls_enabled, tls_port, certificates = self.get_tls_settings()
                wanted_tls_configuration = (tls_port,) + tuple(
                    (
                        str(record.get("certificate_path") or ""),
                        str(record.get("private_key_path") or ""),
                        str(record.get("certbot_domains") or ""),
                        os.path.getmtime(str(record.get("certificate_path") or "")) if os.path.isfile(str(record.get("certificate_path") or "")) else None,
                        os.path.getmtime(str(record.get("private_key_path") or "")) if os.path.isfile(str(record.get("private_key_path") or "")) else None,
                    )
                    for record in certificates
                )
                if not tls_enabled or not certificates:
                    if self.tls_sock is not None:
                        self.close_tls_socket()
                elif self.tls_sock is None or self.tls_configuration != wanted_tls_configuration:
                    self.close_tls_socket()
                    try:
                        self.bind_tls_listener(tls_port, certificates, configuration=wanted_tls_configuration)
                    except (RuntimeError, OSError) as exc:
                        print_developer_log(f"SIP TLS listener unavailable: {exc}")
                self.enabled = bool(enabled or self.tls_sock is not None)
                self.sip_intrusion_cleanup()
                self.maintain_outbound_trunks()
                if self.enabled:
                    settings = {
                        "enable_insecure_sip": str(int(enabled)), "insecure_sip_port": port,
                        "enable_secure_sip": str(int(tls_enabled)), "secure_sip_port": tls_port,
                        "sip_tls_names": valid_names(certificates) if tls_enabled else (),
                    }
                    if settings != last_settings:
                        provisioning.queue_sip_changes(self, settings)
                        last_settings = settings
                    provisioning.sync_dialplans(self)
                else:
                    last_settings = None
            except Exception:
                traceback.print_exc()
            time.sleep(2)

    def pinger_loop(self):
        while not self.stop_event.is_set():
            now = time.time()
            try:
                with self.connect_db() as db, db.cursor() as cur:
                    cur.execute("UPDATE `sip-trunks` SET prov_grace=NULL,prov_grace_until=NULL WHERE prov_grace_until<=%s", (int(now),))
                    db.commit()
            except pymysql.MySQLError:
                traceback.print_exc()
            expired_users = []
            with self.lock:
                for user, exp_time in list(self.registrations.items()):
                    if now > exp_time:
                        expired_users.append(user)
                        del self.registrations[user]
                        self.registration_peers.pop(user, None)
            for user in expired_users:
                auth.update_trunk_status_by_user(user, "Offline")
                _auth_update_trunk_connection_by_user(user, "", "")

            timed_out_pings = []
            with self.lock:
                for cid, info in list(self.pending_pings.items()):
                    if now - info['time'] > 5:
                        timed_out_pings.append(info['ip'])
                        del self.pending_pings[cid]
            for ip in timed_out_pings:
                auth.update_trunk_status_by_ip(ip, "Offline")

            if self.enabled and self.udp_sock:
                ips_to_ping = auth.get_all_ip_trunks()
                for ip in ips_to_ping:
                    call_id = uuid.uuid4().hex
                    branch = uuid.uuid4().hex[:10]
                    tag = uuid.uuid4().hex[:10]
                    local_ip = self.local_ip_for(ip)
                    
                    req = (
                        f"OPTIONS sip:{ip} SIP/2.0\r\n"
                        f"Via: SIP/2.0/UDP {local_ip}:{self.active_port};branch=z9hG4bK{branch}\r\n"
                        f"From: <sip:ping@{local_ip}>;tag={tag}\r\n"
                        f"To: <sip:{ip}>\r\n"
                        f"Call-ID: {call_id}\r\n"
                        f"CSeq: 1 OPTIONS\r\n"
                        f"Max-Forwards: 70\r\n"
                        f"User-Agent: OpenPagingServer\r\n"
                        f"Content-Length: 0\r\n\r\n"
                    )
                    with self.lock:
                        self.pending_pings[call_id] = {'ip': ip, 'time': time.time()}
                    try:
                        self.udp_sock.sendto(req.encode('utf-8'), (ip, 5060))
                    except:
                        auth.update_trunk_status_by_ip(ip, "Offline")
            
            time.sleep(30)

    def start(self):
        connection = self.connect_db()
        try:
            with connection.cursor() as cursor:
                transparent.ensure_schema(cursor)
            connection.commit()
        finally:
            connection.close()
        self.mark_all_outbound_trunks_status("Offline")
        if self.manager_thread is None or not self.manager_thread.is_alive():
            self.stop_event.clear()
            self.manager_thread = threading.Thread(target=self.manager, daemon=True)
            self.manager_thread.start()
        if self.blf_thread is None or not self.blf_thread.is_alive():
            self.blf_thread = threading.Thread(target=self.line_keys.run, args=(self,), name="sip-blf", daemon=True)
            self.blf_thread.start()
        if self.night_ringer_thread is None or not self.night_ringer_thread.is_alive():
            self.night_ringer_thread = threading.Thread(
                target=self.night_ringers.run, args=(self,), name="night-ringer", daemon=True,
            )
            self.night_ringer_thread.start()
        if not getattr(self, "tftp_thread", None) or not self.tftp_thread.is_alive():
            self.tftp_thread = threading.Thread(target=provisioning.serve_tftp, args=(self.connect_db, self.stop_event),
                                                name="phone-provisioning", daemon=True)
            self.tftp_thread.start()
        if self.pinger_thread is None or not self.pinger_thread.is_alive():
            self.pinger_thread = threading.Thread(target=self.pinger_loop, daemon=True)
            self.pinger_thread.start()
        if self.wakeup_thread is None or not self.wakeup_thread.is_alive():
            self.wakeup_thread = threading.Thread(target=wakeup.run_scheduler, args=(self,), name="wake-up-scheduler", daemon=True)
            self.wakeup_thread.start()
        try:
            self.maintain_outbound_trunks()
        except Exception:
            traceback.print_exc()

    def shutdown(self):
        self.stop_event.set()
        with self.lock:
            for _, cancel in self.pending_transparent_calls.values():
                cancel.set()
        self.shutdown_outbound_trunks()
        self.close_sockets()
        with self.lock:
            calls = list(self.calls.values())
            self.calls.clear()
            self.registration_peers.clear()
        for call in calls:
            self.stop_inbound_call_media(call)
        with self.outbound_lock:
            outbound_ids = list(self.outbound_calls.keys())
        for call_id in outbound_ids:
            try:
                self.finish_outbound_call(call_id)
            except Exception:
                pass

sip_server = SipServer()

def start():
    sip_server.start()

def shutdown():
    sip_server.shutdown()

if __name__ == "__main__":
    start()
    while True:
        time.sleep(3600)
